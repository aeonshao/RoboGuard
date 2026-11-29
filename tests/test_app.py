"""Reviewer UI tests: the real Streamlit script, headless, with a fake model and SQLite."""

from pathlib import Path

import pytest
import streamlit as st
from fakes import FakeReviewModel
from streamlit.testing.v1 import AppTest

import roboguard.app.runtime as runtime_module

MAIN = Path(__file__).resolve().parents[1] / "src" / "roboguard" / "app" / "main.py"
TIMEOUT = 120


@pytest.fixture
def app(tmp_path, monkeypatch):
    real_build = runtime_module.build_runtime
    built = []

    def build_for_test():
        rt = real_build(
            model=FakeReviewModel(),
            model_name="fake",
            database_url=f"sqlite:///{tmp_path / 'ui.db'}",
        )
        built.append(rt)
        return rt

    monkeypatch.setattr(runtime_module, "build_runtime", build_for_test)
    st.cache_resource.clear()
    at = AppTest.from_file(str(MAIN), default_timeout=TIMEOUT)
    yield at
    for rt in built:
        rt.close()
    st.cache_resource.clear()


def test_review_page_runs_a_case_and_shows_the_decision(app):
    app.run()
    assert not app.exception
    assert app.title[0].value == "Review a deployment submission"
    assert app.selectbox[0].value[0].startswith("case-")

    app.button[0].click().run()
    assert not app.exception
    assert any("badge[Compliant]" in m.value for m in app.markdown)
    metrics = {m.label: m.value for m in app.metric}
    assert metrics["Proposed action"] == "RECORD_COMPLIANT"
    assert metrics["Human review"] == "Not required"
    assert any("not executed" in c.value for c in app.caption)


def test_unsupported_paste_is_rejected(app):
    app.run()
    app.radio[0].set_value("Paste JSON").run()
    app.text_area[0].input('{"hello": "world"}').run()
    assert not app.exception
    assert any("Unsupported submission" in e.value for e in app.error)
    assert not app.button  # nothing to run


def test_history_lists_past_reviews(app):
    app.run()
    app.button[0].click().run()
    app.switch_page("screens/history.py").run()
    assert not app.exception
    assert app.title[0].value == "Review history"
    assert len(app.dataframe) == 1 and len(app.dataframe[0].value) == 1


def test_startup_failure_shows_a_configuration_page(monkeypatch):
    from roboguard.policy import PolicyError

    def fail():
        raise PolicyError("indoor-amr-deployment-readiness 1.1.0 is a draft")

    monkeypatch.setattr(runtime_module, "build_runtime", fail)
    st.cache_resource.clear()
    at = AppTest.from_file(str(MAIN), default_timeout=TIMEOUT).run()
    assert not at.exception
    assert at.title[0].value == "RoboGuard is not configured correctly"
    assert any("ROBOGUARD_ALLOW_DRAFT_POLICY" in i.value for i in at.info)
    st.cache_resource.clear()


def test_deploy_mode_refuses_ephemeral_sqlite(monkeypatch, tmp_path):
    monkeypatch.setattr(runtime_module.config, "ENV", "deploy")
    with pytest.raises(runtime_module.ConfigurationError, match="ROBOGUARD_DATABASE_URL"):
        runtime_module.build_runtime(
            model=FakeReviewModel(), database_url=f"sqlite:///{tmp_path}/x.db"
        )


def _button(app, label):
    return next(b for b in app.button if b.label == label)


def test_access_code_gates_running_and_uploading(app, monkeypatch):
    monkeypatch.setattr(runtime_module.config, "ACCESS_CODE", "open-sesame")
    app.run()
    assert _button(app, "Run review").disabled
    assert app.radio[0].options == ["Dataset case"]  # no upload or paste
    app.text_input[0].input("wrong")  # type and submit in one step, as in a browser
    _button(app, "Unlock").click().run()
    assert any("Incorrect access code" in e.value for e in app.error)
    assert _button(app, "Run review").disabled
    app.text_input[0].input("open-sesame")
    _button(app, "Unlock").click().run()
    assert not app.exception
    assert not _button(app, "Run review").disabled
    assert not any(b.label == "Unlock" for b in app.button)
    assert app.radio[0].options == ["Dataset case", "Upload JSON", "Paste JSON"]


def test_history_is_open_without_the_code(app, monkeypatch):
    monkeypatch.setattr(runtime_module.config, "ACCESS_CODE", "open-sesame")
    app.run()
    app.switch_page("screens/history.py").run()
    assert not app.exception and app.title[0].value == "Review history"
