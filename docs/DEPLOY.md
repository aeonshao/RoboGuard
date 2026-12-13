# Deploying RoboGuard on Render

The repository contains everything Render needs: `render.yaml` (Blueprint) and
`docker/Dockerfile`. The app is one web service: the Streamlit reviewer UI with the
RoboGuard and External MCP servers running in-process on localhost. Reviews are stored in
Supabase Postgres.

## One-time setup

1. **Push the repository to GitHub.** Render deploys from GitHub; unpushed commits are
   invisible to it.
2. **Create the service**, either way:
   - **Blueprint:** Render dashboard → New → Blueprint → select `RoboGuard`, branch `main`.
     Render reads `render.yaml`.
   - **Manual:** New → Web Service → select the repository, then set Language **Docker**,
     Root Directory *empty*, Dockerfile Path `./docker/Dockerfile`, Docker Build Context
     `.`, Docker Command *empty*, Instance Type Free, Region Oregon, Health Check Path
     `/_stcore/health`.
3. **Set exactly two environment variables** (secrets; never stored in the repository):

   | Key | Value |
   |---|---|
   | `GOOGLE_API_KEY` | Gemini API key, without quotes |
   | `ROBOGUARD_DATABASE_URL` | Supabase **Session pooler** connection string (port 5432) |

   Everything else is preset in the image (see Configuration reference). No MCP secret is
   needed. Optional:
   - `ROBOGUARD_ACCESS_CODE`: running reviews, uploading, approving and rejecting require
     this code (protects the free model quota on a public URL). Review history stays open.
   - `TAVILY_API_KEY`: live standards search for uploaded submissions. Without it, uploads
     use the frozen replay catalog like the dataset cases.
4. **Deploy.** The first build takes about 5 minutes. When the service shows *Live*, open
   its URL (`https://roboguard-….onrender.com`).

Every push to `main` redeploys automatically.

## Verifying a deployment

1. Open the URL. The Review page lists 112 dataset cases; the caption shows
   `Policy indoor-amr-deployment-readiness 1.1.0 (draft) · model google_genai:gemini-3.5-flash-lite · reference date 2026-11-27`.
2. Select `case-071` and run a review. Expect about 3–5 minutes and **Violations found,
   T1, REQUEST_CORRECTION** (empty hours-of-operation declaration).
3. Open **Review history**: the review is listed and opens without re-running.

## What to expect on the free tier

- **Cold starts.** The service sleeps after 15 minutes without traffic; the next visit
  takes about a minute to wake it. Open the URL a few minutes before a demo or grading.
- **Speed.** About 35 model requests per review at 14 requests/minute: 3–5 minutes each.
  One review runs at a time.
- **Daily quota.** Gemini's free tier limits requests per day, so only a limited number of
  new reviews can run per day. Past reviews in **Review history** cost nothing to open;
  run a few representative cases ahead of time for graders to browse.
- **Memory.** Peak about 300 MB during a review, within the 512 MB free instance.

## Configuration reference

Preset in `docker/Dockerfile`. To change one, edit the Dockerfile (preferred, so the
repository stays the source of truth) or set a Render variable with the same name, which
overrides it:

| Key | Value | Why |
|---|---|---|
| `ROBOGUARD_ENV` | `deploy` | Forces LangSmith tracing off; requires a database URL; drafts need opt-in |
| `ROBOGUARD_LLM` | `google_genai:gemini-3.5-flash-lite` | Deployed model |
| `ROBOGUARD_LLM_RPM` | `14` | Stays under the free tier's 15 requests/minute |
| `ROBOGUARD_REFERENCE_DATE` | `2026-11-27` | Frozen reference date of dataset 1.1.0 |
| `ROBOGUARD_ALLOW_DRAFT_POLICY` | `true` | Policy 1.1.0 is still a draft; remove once adopted |

The MCP servers listen only on localhost inside the container and use a token secret the
app generates at startup.

## Troubleshooting

| Symptom | Cause |
|---|---|
| Review shows **system error** "model provider rejected the configuration" | `GOOGLE_API_KEY` is wrong, quoted, or lacks Gemini access |
| App fails to start with a connection error | `ROBOGUARD_DATABASE_URL` is wrong, or the Supabase project is paused (restore it in the Supabase dashboard; free projects pause after inactivity) |
| Page "RoboGuard is not configured correctly" | Read the hint on the page; usually a missing or wrong secret |
| Reviews end **Incomplete** with rate-limit errors in the trajectory | Daily quota exhausted; wait for the reset or use a paid key |

## Running the same image locally

```bash
docker build -f docker/Dockerfile -t roboguard .
docker run --rm -p 8501:8501 --env-file <file with the two secrets> roboguard
```
