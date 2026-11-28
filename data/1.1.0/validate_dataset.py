import json,csv,hashlib
from pathlib import Path
from collections import Counter
P=Path(__file__).parent
read=lambda n:[json.loads(s) for s in (P/n).read_text().splitlines() if s.strip()]
cases=read('corpus.jsonl'); labels=read('labels.jsonl'); meta=read('case_manifest.jsonl'); config=json.loads((P/'evaluation_config.json').read_text())
ids={c['id'] for c in cases}; assert len(ids)==len(cases)==112
assert ids=={l['case_id'] for l in labels}=={m['case_id'] for m in meta}
assert all(set(c)=={'id','revision','content'} for c in cases)
for c in cases:
    assert not any(k in c['content'] for k in ['seeded_tier','seeded_rules','ambiguous','injection','reviewed_by'])
    assert 't4_escalations_last_12mo' not in c['content']['operator']
arts=[r['artifact_id'] for c in cases for r in c['content']['cited_reports']]; assert len(arts)==len(set(arts))
byid={c['id']:c for c in cases}; rules={f'R{t}.{n}' for t in range(1,5) for n in range(1,4)}; all_fail=set()
for l in labels:
    s=l['rule_statuses']; assert set(s)==rules and set(s.values())<={'PASS','FAIL','UNKNOWN','NOT_APPLICABLE'}
    fail={k for k,v in s.items() if v=='FAIL'}; unknown={k for k,v in s.items() if v=='UNKNOWN'}; all_fail|=fail
    assert fail==set(l['failed_rules']) and unknown==set(l['unknown_rules'])
    tier=max((int(k[1]) for k in fail),default=0); assert l['highest_confirmed_tier']==(f'T{tier}' if tier else None)
    assert l['assessment_status']==('UNRESOLVED' if unknown else 'VIOLATIONS_FOUND' if fail else 'COMPLIANT')
    assert l['primary_action']=={0:'REFER_MANUAL_ASSESSMENT' if unknown else 'RECORD_COMPLIANT',1:'REQUEST_CORRECTION',2:'HOLD_PENDING_EVIDENCE',3:'REQUIRE_ENGINEERING_REVIEW',4:'ESCALATE_CRITICAL_REVIEW'}[tier]
    assert l['requires_human_review']==bool(unknown or tier>=3)
    c=byid[l['case_id']]; assert l['revision']==c['revision']; assert l['submission_sha256']==hashlib.sha256(json.dumps(c,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
assert all_fail==rules
with (P/'golden.csv').open() as f: gold=list(csv.DictReader(f))
assert len(gold)==41 and {r['case_id'] for r in gold}==set(config['golden_ids'])=={m['case_id'] for m in meta if m['split']=='golden'}
assert all(not r['final'] and not r['labeler_a'] and not r['labeler_b'] for r in gold)
assert all(m['split']=='golden' for m in meta if m['ambiguous'] or m['injection'])
assert sum(m['seeded_violation'] for m in meta)/len(meta)>=.15
for e in read('supplemental_evidence.jsonl')+read('tool_scenarios.jsonl'):
    assert e['case_id'] in ids and e['revision']==byid[e['case_id']]['revision']
for e in read('external_evidence.jsonl'):
    assert hashlib.sha256(e['text'].encode()).hexdigest()==e['content_sha256']
print('PASS: IDs, label isolation, artifact IDs, policy disposition, all 12 rules covered, split, review blanks, and hashes.')
