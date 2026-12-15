import json

import pytest

import link_account_tool as link
import video_analysis_tool as video


# --- video analysis --------------------------------------------------------------
@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(video, "S3_BUCKET_OWNER", "account-id")


def stub_bedrock(monkeypatch, response=None, error=None):
    """Real bedrock-runtime client with a Stubber: request shapes are checked against botocore."""
    import io

    import boto3
    from botocore.stub import ANY, Stubber

    client = boto3.client("bedrock-runtime", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x")
    stubber = Stubber(client)
    expected = {"modelId": video.VIDEO_MODEL_ID, "body": ANY}
    if error:
        stubber.add_client_error("invoke_model", service_error_code=error, service_message="bad s3://agent-bucket/x")
    else:
        body = io.BytesIO(json.dumps(response).encode())
        stubber.add_response("invoke_model", {"body": body, "contentType": "application/json"}, expected)
    sent = []
    original = client.invoke_model

    def invoke_model(**kwargs):
        sent.append(json.loads(kwargs["body"]))
        return original(**kwargs)

    client.invoke_model = invoke_model
    stubber.activate()
    monkeypatch.setattr(video, "_bedrock", lambda: client)
    return sent


def test_default_model_is_pegasus_1_5():
    assert video.VIDEO_MODEL_ID == "global.twelvelabs.pegasus-1-5-v1:0"


def test_video_id_round_trips_and_hides_bucket_name():
    uri = "s3://channel-media-bucket/ig-videos/m1.mp4"
    video_id = video.video_id_for(uri)
    assert "channel-media-bucket" not in video_id and "/" not in video_id
    assert video.resolve_s3_uri(video_id) == uri
    assert video.resolve_s3_uri(uri) == uri


def test_invalid_video_paths_are_rejected():
    for bad in ("https://example.com/a.mp4", "s3://Bad_Bucket/a.mp4", "s3://bucket/a b.mp4", "video/a.mp4",
                "65f1a2b3c4d5", video.video_id_for("s3://x/a")[:-1] + "!", "", None, 5):
        assert video.resolve_s3_uri(bad) is None


def test_unconfigured_and_invalid_path(monkeypatch, configured):
    out = video.video_analysis(video_path="https://example.com/a.mp4")
    assert out["status"] == "error" and "S3 URI" in out["content"][0]["text"]
    monkeypatch.setattr(video, "S3_BUCKET_OWNER", "")
    out = video.video_analysis(video_path="s3://agent-bucket/video/a.mp4")
    assert out["content"][0]["text"] == "Video analysis is not configured."


def test_cdk_asset_bucket_is_blocked(monkeypatch, configured):
    monkeypatch.setattr(video, "_bedrock", lambda: pytest.fail("Bedrock must not be called"))
    for path in ("s3://cdk-hnb659fds-assets-account-id-us-east-1/code.zip",
                 video.video_id_for("s3://cdk-hnb659fds-assets-account-id-us-east-1/code.zip")):
        assert video.video_analysis(video_path=path) == {"status": "error", "content": [{"text": video.GENERIC_ERROR}]}


def test_invoke_model_request_and_response(monkeypatch, configured):
    sent = stub_bedrock(monkeypatch, {"message": "A dog runs.", "stopReason": "stop"})
    out = video.video_analysis(video_path="s3://agent-bucket/video/a.mp4", prompt="What happens?", temperature=7)
    assert out["content"][0]["json"] == {
        "video_id": video.video_id_for("s3://agent-bucket/video/a.mp4"),
        "response": "A dog runs.",
        "truncated": False,
    }
    assert sent == [{
        "inputPrompt": "What happens?",
        "mediaSource": {"s3Location": {"uri": "s3://agent-bucket/video/a.mp4", "bucketOwner": "account-id"}},
        "temperature": 1.0,
        "maxOutputTokens": video.MAX_OUTPUT_TOKENS,
    }]
    assert 512 <= video.MAX_OUTPUT_TOKENS <= 98304


def test_follow_up_by_video_id_uses_default_prompt_and_flags_truncation(monkeypatch, configured):
    sent = stub_bedrock(monkeypatch, {"message": "Long...", "stopReason": "length"})
    out = video.video_analysis(video_path=video.video_id_for("s3://channel-bucket/video/a.mp4"))
    assert sent[0]["inputPrompt"] == video.DEFAULT_PROMPT
    assert sent[0]["mediaSource"]["s3Location"]["uri"] == "s3://channel-bucket/video/a.mp4"
    assert out["content"][0]["json"]["truncated"] is True


def test_bedrock_errors_are_generic(monkeypatch, configured):
    stub_bedrock(monkeypatch, error="ValidationException")
    out = video.video_analysis(video_path="s3://agent-bucket/video/a.mp4", prompt="q")
    assert out == {"status": "error", "content": [{"text": video.GENERIC_ERROR}]}


def test_bedrock_client_has_timeouts():
    video._bedrock.cache_clear()
    config = video._bedrock().meta.config
    assert config.read_timeout == 240 and config.connect_timeout == 10
    video._bedrock.cache_clear()


# --- link account ----------------------------------------------------------------
def test_normalize_identifier():
    assert link.normalize_identifier("whatsapp", "+1 202-555-0100") == ("12025550100", None)
    assert link.normalize_identifier("whatsapp", "abc")[1] is not None
    assert link.normalize_identifier("instagram", "@maria_dev") == ("maria_dev", None)
    assert link.normalize_identifier("instagram", "bad name!")[1] is not None
    assert link.normalize_identifier("telegram", "x")[1] is not None


class FakeTable:
    def __init__(self, users):
        self.users = {u["user_id"]: dict(u) for u in users}
        self.scan_kwargs = []

    def get_item(self, Key):
        item = self.users.get(Key["user_id"])
        return {"Item": item} if item else {}

    def query(self, **kw):
        phone = kw["KeyConditionExpression"]._values[1]
        return {"Items": [u for u in self.users.values() if u.get("wa_phone") == phone]}

    def scan(self, **kw):
        self.scan_kwargs.append(kw)
        # emulate two pages: the match is only on the second page
        if "ExclusiveStartKey" not in kw:
            return {"Items": [], "LastEvaluatedKey": {"user_id": "x"}}
        return {"Items": [u for u in self.users.values() if u.get("ig_username") == "maria_dev"]}

    def update_item(self, Key, ExpressionAttributeValues, **kw):
        user = self.users[Key["user_id"]]
        for k, v in ExpressionAttributeValues.items():
            user[k.lstrip(":") if k not in (":p", ":u", ":v") else {":p": "wa_phone", ":u": "ig_username", ":v": "wa_phone"}[k]] = v

    def delete_item(self, Key):
        self.users.pop(Key["user_id"], None)


class FakeToolContext:
    def __init__(self, user):
        self.invocation_state = {link.VERIFIED_USER_KEY: user} if user is not None else {}


def run_link(table, channel, ident, user="user-1"):
    link._table = table
    try:
        return link.link_account(
            link_channel=channel, link_identifier=ident, tool_context=FakeToolContext(user)
        )
    finally:
        link._table = None


def test_link_fails_closed_without_verified_user():
    table = FakeTable([{"user_id": "user-1"}])
    assert run_link(table, "whatsapp", "12025550100", user=None)["status"] == "error"
    assert "wa_phone" not in table.users["user-1"]


def test_link_has_no_model_supplied_user_argument():
    props = link.link_account.tool_spec["inputSchema"]["json"]["properties"]
    assert set(props) == {"link_channel", "link_identifier"}


def test_link_merge_is_off_by_default():
    assert link.ALLOW_MERGE is False


def test_link_validates_inputs_before_touching_dynamodb():
    assert run_link(FakeTable([]), "whatsapp", "nope")["status"] == "error"
    assert run_link(FakeTable([]), "whatsapp", "12025550100", user="../bad")["status"] == "error"


def test_link_scan_paginates_and_merges(monkeypatch):
    monkeypatch.setattr(link, "ALLOW_MERGE", True)
    table = FakeTable([{"user_id": "user-1", "wa_phone": "111111111"}, {"user_id": "user-2", "ig_username": "maria_dev"}])
    out = run_link(table, "instagram", "@maria_dev")
    assert out["status"] == "linked"
    assert len(table.scan_kwargs) == 2
    assert all("Limit" not in kw for kw in table.scan_kwargs)
    assert "user-2" not in table.users


def test_link_merge_can_be_disabled(monkeypatch):
    monkeypatch.setattr(link, "ALLOW_MERGE", False)
    table = FakeTable([{"user_id": "user-1"}, {"user_id": "user-2", "wa_phone": "12025550100"}])
    out = run_link(table, "whatsapp", "+12025550100")
    assert out["status"] == "error"
    assert "user-2" in table.users


def test_link_registers_new_identifier(monkeypatch):
    table = FakeTable([{"user_id": "user-1"}])
    out = run_link(table, "whatsapp", "12025550100")
    assert out["status"] == "linked"
    assert table.users["user-1"]["wa_phone"] == "12025550100"


def test_link_never_touches_other_users_record():
    table = FakeTable([{"user_id": "user-1"}, {"user_id": "user-victim", "wa_phone": "111111111"}])
    run_link(table, "whatsapp", "12025550100", user="user-1")
    assert table.users["user-victim"]["wa_phone"] == "111111111"


def test_link_unknown_current_user():
    assert run_link(FakeTable([]), "whatsapp", "12025550100")["status"] == "error"
