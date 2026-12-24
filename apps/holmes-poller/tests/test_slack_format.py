"""Tests for slack_format.py and for the cards, threads and repeats built with it (0.7.0)."""

import json
import re

import pytest

import poller
import slack_format as fmt
from test_poller import (  # noqa: F401  (fixtures)
    ALERT,
    FakeRedis,
    FakeSession,
    _bot_posts,
    _cycle,
    _notes,
    _slack_posts,
    base_env,
    bot_env,
    cfg,
    k8s_infra_env,
    ksm_job_failed,
)

ENTRY = {
    "problems": [1],
    "what": "The nightly backup job fails; the app works.",
    "why": "The job lacks a secret.",
    "certainty": "confirmed",
    "action": "Add the secret to app/externalsecret.yaml.",
}
DETAILS = "## (a) Root cause\n\n**The `fleet` job** lacks a secret.\n\n- one\n- two"


def with_summary(*entries, details=DETAILS):
    return f"```summary\n{json.dumps(list(entries))}\n```\n\n{details}"


@pytest.fixture(autouse=True)
def no_pause(monkeypatch):
    monkeypatch.setattr(poller, "_THREAD_PAUSE_SECONDS", 0)


def card_text(post):
    parts = []
    for block in post["json"]["blocks"]:
        parts += [e["text"] for e in block.get("elements", [])] or [block["text"]["text"]]
    return "\n".join(parts)


# --- Markdown -> Slack ---------------------------------------------------------------


@pytest.mark.parametrize(
    "markdown,slack",
    [
        ("## Root cause (confirmed)", "*Root cause (confirmed)*"),
        ("### (a) The `x` **is** down", "*(a) The `x` is down*"),
        ("**`TargetDown` is a false positive.**", "*`TargetDown` is a false positive.*"),
        ("1 down = **50 %**, as expected", "1 down = *50 %*, as expected"),
        ("- **Checked:** fine", "• *Checked:* fine"),
        ("`a ** b` and `x < y`", "`a ** b` and `x &lt; y`"),
        ("see [docs](https://example.invalid/a)", "see <https://example.invalid/a|docs>"),
        ("a\n\n---\n\nb", "a\n\nb"),
        ('a\n\n<< {"type": "promql", "tool_call_id": "x"} >>\n\nb', "a\n\nb"),
    ],
)
def test_to_mrkdwn(markdown, slack):
    assert fmt.to_mrkdwn(markdown) == slack


def test_tables_become_one_line_per_row():
    table = "| pod | used | limit |\n|---|---:|---|\n| `a` | 98 % | 1Gi |\n| b | | 2Gi |"
    assert fmt.to_mrkdwn(table) == "• *`a`* · used: 98 % · limit: 1Gi\n• *b* · limit: 2Gi"


def test_code_blocks_are_only_escaped():
    text = "```bash\n# not a heading\necho '**x**' > /tmp/a\n```"
    assert fmt.to_mrkdwn(text) == "```\n# not a heading\necho '**x**' &gt; /tmp/a\n```"


def test_untrusted_text_cannot_mention_or_link():
    session_text = "<!channel> <https://evil.invalid|click> <@U123>"
    assert "<" not in fmt.to_mrkdwn(session_text)
    lines = fmt.answer_lines(fmt.Summary(why=session_text, action=session_text), session_text)
    assert "<" not in lines


def test_chunks_fit_and_keep_code_blocks_closed():
    code = "```\n" + "\n".join(f"line {n} " + "x" * 80 for n in range(120)) + "\n```"
    text = "\n\n".join(["word " * 150] * 6 + [code, "y" * 7000, "end"])
    parts = fmt.chunks(text)
    assert all(len(p) <= 3000 and p.count("```") % 2 == 0 for p in parts)
    assert all(f"line {n} " in "\n".join(parts) for n in range(120))
    assert sum(p.count("y") for p in parts) == 7000 and parts[-1].endswith("end")


def test_a_very_long_analysis_is_cut_with_a_pointer():
    parts = fmt.thread_messages("\n\n".join(["word " * 200] * 60))
    assert len(parts) == fmt.MAX_THREAD_PARTS
    assert "Alerta" in parts[-1] and all(len(p) <= 3000 for p in parts)


# --- the summary ---------------------------------------------------------------------


def test_summary_block_is_read_and_removed():
    (entry,), rest = fmt.split_summary("I found a skill.\n\n" + with_summary(ENTRY))
    assert (entry.why, entry.certainty, entry.problems) == (ENTRY["why"], "confirmed", [1])
    assert "```" not in rest and rest.startswith("I found a skill.") and "Root cause" in rest


@pytest.mark.parametrize("body", ["not json", "[]", '["x"]', '[{"what": "only this"}]', "null"])
def test_unusable_summary_block_is_dropped(body):
    assert fmt.split_summary(f"```summary\n{body}\n```\nrest") == ([], "rest")


def test_other_json_blocks_are_evidence():
    text = 'Log:\n```json\n{"status": "failed"}\n```\nrest'
    assert fmt.split_summary(text) == ([], text)


def test_summary_values_are_bounded():
    entry = ENTRY | {"why": "long " * 300, "certainty": "very sure", "problems": "1"}
    ((summary,), _) = fmt.split_summary(with_summary(entry))
    assert len(summary.why) <= 340 and summary.why.endswith("…")
    assert summary.certainty == "" and summary.problems == []


def test_salvage_reads_an_analysis_without_a_summary():
    text = (
        "## Root cause (confirmed)\n\n**`TargetDown` for `job=\"mail-triage\"` is a monitoring false "
        "positive caused by a label collision.**\n\nChain of evidence:\n\n1. a\n\n"
        "## (d) Remediation\n\n1. Give the Service its own selector.\n2. Later."
    )
    summary = fmt.salvage(text)
    assert summary.why.startswith('TargetDown for job="mail-triage" is a monitoring false positive')
    assert summary.action == "Give the Service its own selector."


@pytest.mark.parametrize(
    "text",
    [
        "root cause",
        "## Root cause\n\nDaemonSet `openbao-keytest` (ns `openbao-keytest`)",
        "## Root cause\n\n| pod | state |\n|---|---|\n| a | is down |",
        "## Remediation\n\n1. On each failing node run as root:\n   - something\n2. Confirm it.",
    ],
)
def test_salvage_prefers_nothing_to_a_wrong_answer(text):
    assert fmt.salvage(text) == fmt.Summary()


# --- cards, threads and repeats ------------------------------------------------------


def test_prompt_asks_for_the_summary():
    prompt = poller.build_prompt("k8s-infra", "i-1", [dict(ALERT)], [])
    assert "```summary" in prompt and "ONE next step" in prompt


def test_analysis_is_a_short_card_with_a_thread(bot_env, cfg):  # noqa: F811
    session = FakeSession(alerts=[ksm_job_failed("j1")], analysis=with_summary(ENTRY))
    _cycle(session, FakeRedis(), cfg)
    card, *replies = _bot_posts(session, "#incidents")
    text = card_text(card)
    assert "Production" in text and "KubeJobFailed" in text
    assert f"*What:* {ENTRY['what']}" in text
    assert f"*Why:* {ENTRY['why']} _(confirmed)_" in text
    assert f"*Do:* {ENTRY['action']}" in text
    assert len(text) < 900 and "Root cause" not in text
    assert "thread_ts" not in card["json"]
    # The thread hangs below the card and holds the converted analysis, without the JSON.
    (reply,) = replies
    assert reply["json"]["thread_ts"] and "reply_broadcast" not in reply["json"]
    assert reply["json"]["text"].startswith("*(a) Root cause*") and "certainty" not in str(reply)
    # The Alerta note is readable as well.
    note = _notes(session)[0]["json"]["text"]
    assert f"Why: {ENTRY['why']}" in note and "```summary" not in note and "## (a)" in note


def test_repeat_is_one_reply_in_the_same_thread(bot_env, cfg):  # noqa: F811
    r = FakeRedis()
    first = FakeSession(alerts=[ksm_job_failed("j1")], analysis=with_summary(ENTRY))
    _cycle(first, r, cfg)
    thread = _bot_posts(first)[1]["json"]["thread_ts"]
    for day in (2, 3):
        r.advance(86400 + 1)
        again = FakeSession(alerts=[ksm_job_failed(f"j{day}")])
        _cycle(again, r, cfg)
        (post,) = _bot_posts(again)
        assert post["json"]["thread_ts"] == thread and post["json"]["reply_broadcast"] is True
        text = card_text(post)
        assert f"{day}{'nd' if day == 2 else 'rd'} time this week" in text
        assert ENTRY["why"] in text and ENTRY["action"] in text and "Root cause" not in text


def test_repeat_of_an_analysis_without_a_thread_starts_one(bot_env, cfg):  # noqa: F811
    r = FakeRedis()
    bot_env.delenv("SLACK_BOT_TOKEN")  # As stored by 0.6.0 or posted through a webhook.
    _cycle(FakeSession(alerts=[ksm_job_failed("j1")], analysis=DETAILS), r, cfg)
    bot_env.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    r.advance(86400 + 1)
    second = FakeSession(alerts=[ksm_job_failed("j2")])
    _cycle(second, r, cfg)
    card, reply = _bot_posts(second)
    assert "thread_ts" not in card["json"] and "Root cause" in reply["json"]["text"]
    r.advance(86400 + 1)
    third = FakeSession(alerts=[ksm_job_failed("j3")])
    _cycle(third, r, cfg)
    (post,) = _bot_posts(third)
    assert post["json"]["thread_ts"] == reply["json"]["thread_ts"]


def test_a_refused_thread_reply_becomes_a_new_message(bot_env):  # noqa: F811
    class Gone(FakeSession):
        def post(self, url, json=None, headers=None, timeout=None):
            self.slack_api_payload = (
                {"ok": False, "error": "thread_not_found"} if json.get("reply_broadcast") else None
            )
            return super().post(url, json=json, headers=headers, timeout=timeout)

    session = Gone()
    ts = poller.post_incident(session, "k8s-infra", "t", [fmt.section("card")], DETAILS, "1.1")
    refused, card, reply = _bot_posts(session)
    assert ts and ts != "1.1" and reply["json"]["thread_ts"] == ts
    assert _slack_posts(session) == []


def test_each_cause_has_its_own_section(bot_env, cfg):  # noqa: F811
    alerts = [
        dict(ALERT, id="1", event="A", severity="critical"),
        dict(ALERT, id="2", event="B", severity="warning"),
        dict(ALERT, id="3", event="C", severity="warning"),
    ]
    numbers = {p[0]["event"]: n for n, p in enumerate(poller.group_alerts(alerts), 1)}
    analysis = with_summary(
        ENTRY | {"problems": [numbers["A"], numbers["C"]], "why": "shared cause"},
        ENTRY | {"problems": [numbers["B"]], "why": "other cause"},
    )
    _, blocks = poller.build_slack_card("i-1", "k8s-home", alerts, analysis)
    assert blocks[0]["text"]["text"] == ":red_circle: Home · 3 problems"
    shared, other = [b["text"]["text"] for b in blocks if b["type"] == "section"]
    assert "*A" in shared and "*C" in shared and "shared cause" in shared
    assert "*B" in other and "other cause" in other and "shared" not in other


def test_card_without_a_summary_shows_the_alert_text(cfg):  # noqa: F811
    alert = dict(ALERT, text="100% of the targets are down <!here>")
    text, blocks = poller.build_slack_card("i-1", "k8s-home", [alert], "no structure at all")
    body = blocks[1]["text"]["text"]
    assert "*What:* 100% of the targets are down &lt;!here&gt;" in body and "see the thread" in body
    assert "<!here>" not in text


def test_blocks_stay_within_slack_limits(cfg):  # noqa: F811
    alerts = [
        dict(ALERT, id=str(n), event=f"Event{n}" + "x" * 90, text="long " * 400) for n in range(5)
    ]
    for analysis in ("no summary", with_summary(ENTRY | {"problems": [], "why": "w " * 900})):
        text, blocks = poller.build_slack_card("i-1", "k8s-home", alerts, analysis)
        assert len(blocks) <= 50 and len(blocks[0]["text"]["text"]) <= 150
        assert all(len(b["text"]["text"]) <= 3000 for b in blocks if b["type"] == "section")
        assert not re.search(r"\n", text) and len(text) <= 450


@pytest.mark.parametrize(
    "obj,name",
    [
        ("elastic/cronjob/x", "elastic/x"),
        ("-/node/k8s-master-05", "k8s-master-05"),
        ("mail-triage/alert/-", "mail-triage"),
        ("-/alert/-", ""),
    ],
)
def test_friendly_object(obj, name):
    assert poller.friendly_object(obj) == name
