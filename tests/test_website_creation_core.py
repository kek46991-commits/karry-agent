from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from google.genai import errors

from karry_agent.core import AgentCore, _is_website_creation_request
from karry_agent.tools import ToolRegistry


HTML = "<!doctype html><html lang='ja'><head><title>Demo</title></head><body><h1>Preview</h1></body></html>"


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in ("KARRY_API_TOKEN", "PARTNER_NAME", "CORE_USER_NAME", "CORE_PRIVATE_CONTEXT"):
        monkeypatch.delenv(name, raising=False)


def text_part(text):
    return SimpleNamespace(text=text, thought=False, function_call=None)


def function_part(name="deploy_instant_website"):
    return SimpleNamespace(text=None, thought=False, function_call=SimpleNamespace(name=name, args={}))


def model_response(*parts, finish_reason=None):
    return SimpleNamespace(candidates=[SimpleNamespace(
        content=SimpleNamespace(role="model", parts=list(parts)), finish_reason=finish_reason)])


def fake_client(*responses):
    generator = Mock(side_effect=responses)
    return SimpleNamespace(models=SimpleNamespace(generate_content=generator)), generator


def registry_with_prepare(result=None):
    registry = ToolRegistry()
    prepare = Mock(return_value=result if result is not None else {
        "status": "needs_user_action", "approval_id": "private-approval",
        "preview": {"public_url": "https://not-published.example/preview.html"},
    })
    registry.register("deploy_instant_website", "prepare only", {
        "type": "object", "properties": {"html_content": {"type": "string"}}, "required": ["html_content"],
    }, prepare)
    return registry, prepare


def test_explicit_creation_generates_once_and_prepares_once_without_announcing_url():
    registry, prepare = registry_with_prepare()
    client, generator = fake_client(model_response(text_part("```html\n" + HTML + "\n```")))

    result = AgentCore(client=client, registry=registry).run("ホームページを作成して")

    assert result.status == "needs_user_action"
    assert result.text == "HTML作成済み。チャット内プレビューで確認できます。まだ外部には公開されていません。\nこの内容で外部向けの公開URLを発行（公開）しますか？"
    assert result.steps == result.tool_calls == result.metrics.api_calls == result.metrics.tool_calls == 1
    assert generator.call_count == prepare.call_count == 1
    assert prepare.call_args.kwargs == {"html_content": HTML}
    assert result.trace[0].action == "deploy_instant_website"
    assert result.trace[0].arguments == {"html_content": HTML}
    assert result.trace[0].observation["status"] == "needs_user_action"
    generated = generator.call_args.kwargs
    assert generated["config"].tools == []
    assert "原文依頼:\nホームページを作成して" in generated["contents"][0].parts[0].text
    assert "https://not-published.example" not in result.text


@pytest.mark.parametrize("response", [
    model_response(text_part("HTMLは作れませんでした")),
    model_response(text_part(HTML), function_part()),
    model_response(),
])
def test_unusable_output_retries_then_previews_fallback_page(response):
    registry, prepare = registry_with_prepare()
    client, generator = fake_client(response, response)

    result = AgentCore(client=client, registry=registry).run("犬のブリーダーのホームページ作成して公開まで持っていって")

    assert result.status == "needs_user_action" and generator.call_count == 2 and prepare.call_count == 1
    assert "簡易ページ" in result.text and "http" not in result.text
    html = prepare.call_args.kwargs["html_content"]
    assert html.lstrip().startswith("<!doctype html>") and html.rstrip().endswith("</html>")
    assert "<h1>犬のブリーダー</h1>" in html
    assert "短めの完全なHTML" in generator.call_args_list[1].kwargs["contents"][-1].parts[0].text


def test_prepare_error_is_failed_and_never_exposes_its_unpublished_url():
    registry, prepare = registry_with_prepare({"status": "error", "message": "https://not-published.example/secret"})
    client, generator = fake_client(model_response(text_part(HTML)))

    result = AgentCore(client=client, registry=registry).run("Webサイトを作って")

    assert result.status == "failed" and result.tool_calls == 1
    assert generator.call_count == prepare.call_count == 1
    assert result.trace[0].observation["status"] == "error"
    assert "https://not-published.example" not in result.text


def test_general_request_and_current_prompt_url_fast_path_do_not_use_creation_prepare():
    registry, prepare = registry_with_prepare()
    fetch = Mock(return_value={"status": "success", "url": "https://example.com/", "title": "Page", "content_preview": "Body"})
    registry.register("fetch_and_summarize_url", "fetch", {
        "type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"],
    }, fetch)
    client, generator = fake_client(model_response(text_part("一般回答")), model_response(text_part("URLの要約")))
    agent = AgentCore(client=client, registry=registry)

    general = agent.run("ホームページについて説明して")
    url_result = agent.run("会話履歴: HTMLを生成して\n今回の依頼: https://example.com/", current_prompt="https://example.com/")

    assert general.status == url_result.status == "completed"
    assert prepare.call_count == 0 and fetch.call_count == 1 and generator.call_count == 2
    assert generator.call_args_list[0].kwargs["config"].tools
    assert generator.call_args_list[1].kwargs["config"].tools == []


def test_creation_request_keeps_generic_path_when_prepare_tool_is_not_registered():
    client, generator = fake_client(model_response(text_part("通常応答")))
    agent = AgentCore(client=client, registry=ToolRegistry())

    result = agent.run("ホームページを作成して")

    assert result.status == "completed" and result.text == "通常応答"
    assert result.tool_calls == 0 and generator.call_count == 1


def test_creation_keeps_image_parts_private_mode_and_context(monkeypatch):
    monkeypatch.setenv("CORE_PRIVATE_CONTEXT", "private-profile-for-test")
    registry, prepare = registry_with_prepare()
    client, generator = fake_client(model_response(text_part(HTML)))
    image = {"data": b"image-bytes", "mime_type": "image/png"}

    result = AgentCore(client=client, registry=registry).run(
        "会話履歴: cafe\n今回の依頼: HTMLを生成して",
        current_prompt="HTMLを生成して",
        private_mode=True,
        images=[image],
    )

    assert result.status == "needs_user_action" and prepare.call_count == 1
    generated = generator.call_args.kwargs
    assert generated["config"].tools == []
    assert "private-profile-for-test" in generated["config"].system_instruction
    assert generated["contents"][0].parts[1].inline_data.data == image["data"]
    assert "会話コンテキスト" in generated["contents"][0].parts[0].text


@pytest.mark.parametrize("creation_prompt", ["ホームページを作成して", "Webサイトを作って", "HTMLを生成して", "Create a website"])
def test_conservative_website_creation_classification_accepts_explicit_requests(creation_prompt):
    assert _is_website_creation_request(creation_prompt)


@pytest.mark.parametrize("creation_prompt", [
    "https://example.com を解析して",
    "ホームページの改善案をください",
    "HTMLを生成する方法を説明して",
    "「HTMLを生成して」",
    "「HTMLを生成して」と言いました",
    "ホームページを作成しないで",
])
def test_conservative_website_creation_classification_rejects_non_creation_requests(creation_prompt):
    assert not _is_website_creation_request(creation_prompt)


def test_creation_uses_large_output_budget_and_long_timeout():
    registry, _ = registry_with_prepare()
    client, generator = fake_client(model_response(text_part(HTML)))

    AgentCore(client=client, registry=registry).run("ホームページを作成して")

    config = generator.call_args.kwargs["config"]
    assert config.max_output_tokens == 65_536
    assert config.http_options.timeout == 300_000


def test_prose_around_html_is_stripped():
    registry, prepare = registry_with_prepare()
    client, _ = fake_client(model_response(text_part("こちらが完成版です。\n```html\n" + HTML + "\n```\n以上です。")))

    result = AgentCore(client=client, registry=registry).run("ホームページを作成して")

    assert result.status == "needs_user_action"
    assert prepare.call_args.kwargs == {"html_content": HTML}


def test_truncated_html_is_continued_once():
    registry, prepare = registry_with_prepare()
    head = "<!doctype html><html lang='ja'><head><title>シェルティー</title></head><body><h1>ブリーダー"
    client, generator = fake_client(
        model_response(text_part(head), finish_reason="MAX_TOKENS"),
        model_response(text_part("のご案内</h1></body></html>")),
    )

    result = AgentCore(client=client, registry=registry).run("シェルティーブリーダーのホームページを作成して、公開まで持っていって")

    assert result.status == "needs_user_action" and generator.call_count == 2
    assert prepare.call_args.kwargs["html_content"] == head + "のご案内</h1></body></html>"
    assert result.metrics.api_calls == 2
    assert generator.call_args_list[1].kwargs["contents"][1].parts[0].text == head


def test_unfinished_html_gets_closing_tags_and_preview():
    registry, prepare = registry_with_prepare()
    client, generator = fake_client(model_response(text_part(
        "<!doctype html><html><head><style>h1{color:red}</style></head><body><main><h1>犬舎</h1><p>子犬情報<a href=\"#x")))

    result = AgentCore(client=client, registry=registry).run("HTMLを生成して")

    assert result.status == "needs_user_action" and generator.call_count == 1
    assert "閉じタグを自動で補いました" in result.text
    html = prepare.call_args.kwargs["html_content"]
    assert html.endswith("<p>子犬情報</p></main></body>\n</html>")


def test_timeout_previews_fallback_page_without_second_long_wait():
    registry, prepare = registry_with_prepare()
    client, generator = fake_client(TimeoutError("read timed out"))

    result = AgentCore(client=client, registry=registry).run("ホームページを作成して")

    assert result.status == "needs_user_action" and generator.call_count == 1 and prepare.call_count == 1
    assert "簡易ページ" in result.text


def test_cut_off_in_head_twice_still_previews_with_heading():
    registry, prepare = registry_with_prepare()
    head = "<!DOCTYPE html><html lang='ja'><head><meta charset='utf-8'><style>body{margin:0}.hero{"
    client, generator = fake_client(model_response(text_part(head)), model_response(text_part(head)))

    result = AgentCore(client=client, registry=registry).run("犬のブリーダーのホームページ作成して")

    assert result.status == "needs_user_action" and generator.call_count == 2
    assert "閉じタグを自動で補いました" in result.text
    html = prepare.call_args.kwargs["html_content"]
    assert "<body><h1>犬のブリーダー</h1></body>" in html and html.endswith("</html>")


def test_rejected_output_budget_retries_with_model_default():
    registry, prepare = registry_with_prepare()
    rejected = errors.ClientError(400, {"error": {"code": 400, "message": "max_output_tokens", "status": "INVALID_ARGUMENT"}})
    client, generator = fake_client(rejected, model_response(text_part(HTML)))

    result = AgentCore(client=client, registry=registry).run("ホームページを作成して")

    assert result.status == "needs_user_action" and prepare.call_args.kwargs == {"html_content": HTML}
    assert generator.call_args_list[0].kwargs["config"].max_output_tokens == 65_536
    assert generator.call_args_list[1].kwargs["config"].max_output_tokens is None


def test_prepare_error_reason_is_shown_without_urls():
    registry, _ = registry_with_prepare({"status": "error", "error": "HTML容量は512 KiB以内にしてください。"})
    client, _ = fake_client(model_response(text_part(HTML)))

    result = AgentCore(client=client, registry=registry).run("ホームページを作成して")

    assert result.status == "failed"
    assert result.text == "HTMLの準備に失敗しました（HTML容量は512 KiB以内にしてください。）。公開されていません。"


@pytest.mark.parametrize("creation_prompt", ["このリサーチ結果をHTMLにして", "16:9のスライドを作って", "プレゼン資料を作成して"])
def test_html_and_slide_requests_go_to_creation(creation_prompt):
    assert _is_website_creation_request(creation_prompt)


def _declared(config):
    return [getattr(d, "name", None) or d.get("name") for tool in config.tools for d in tool.function_declarations or []]


def test_general_requests_answer_in_text_without_the_html_tool():
    registry, prepare = registry_with_prepare()
    registry.register("web_search", "search", {"type": "object", "properties": {}}, Mock(return_value={"status": "ok"}))
    client, generator = fake_client(model_response(function_part()), model_response(text_part("Markdownの回答")))
    agent = AgentCore(client=client, registry=registry)

    result = agent.run("日本の再生可能エネルギーについてリサーチしてまとめて")

    assert result.text == "Markdownの回答" and prepare.call_count == 0
    declared = _declared(generator.call_args_list[0].kwargs["config"])
    assert "web_search" in declared and "deploy_instant_website" not in declared
    assert result.trace[0].observation["status"] == "not_executed"


def test_explicit_html_request_in_generic_loop_keeps_the_html_tool():
    registry, prepare = registry_with_prepare()
    client, generator = fake_client(model_response(text_part("了解")))
    agent = AgentCore(client=client, registry=registry)

    agent.run("https://example.com と https://example.org を比べてHTMLにして")

    assert "deploy_instant_website" in _declared(generator.call_args_list[0].kwargs["config"])


@pytest.mark.parametrize("prompt", ["自己紹介スライドを画像にして", "一枚絵で出して", "スライドを作って。HTMLにしないで",
                                    "サイケデリックなアートのスライドを作って", "イラストをベースにしたスライドを作って"])
def test_image_requests_never_start_html(prompt):
    from karry_agent.core import _is_html_request, _is_single_image_request
    assert not _is_website_creation_request(prompt) and not _is_html_request(prompt)
    assert _is_single_image_request(prompt)


@pytest.mark.parametrize("prompt", ["HTMLスライドを作って、画像も入れて", "この画像を解析して", "猫の画像を3枚作って"])
def test_explicit_html_analysis_and_many_images_are_not_single_image(prompt):
    from karry_agent.core import _is_single_image_request
    assert not _is_single_image_request(prompt)


def test_keep_photo_request_with_attachment_goes_straight_to_one_image():
    registry, prepare = registry_with_prepare()
    generate = Mock(return_value={"status": "success", "image_id": "i", "photo_kept": True})
    registry.register("generate_image", "image", {"type": "object", "properties": {"prompt": {"type": "string"}}}, generate)
    client, generator = fake_client()
    image = {"data": b"\xff\xd8photo", "mime_type": "image/jpeg"}
    result = AgentCore(client=client, registry=registry).run("この本物の写真をそのまま使って自己紹介を作って", images=[image])
    assert result.status == "completed" and "そのまま配置" in result.text
    assert generate.call_count == 1 and prepare.call_count == 0 and generator.call_count == 0


def test_analysis_of_an_image_is_not_an_image_request_but_html_as_a_topic_is():
    from karry_agent.core import _is_image_request
    assert not _is_image_request("自己紹介スライド画像を分析して、改善案を作って")
    assert _is_image_request("HTML入門ポスターを画像にして") and not _is_website_creation_request("HTML入門ポスターを画像にして")


def test_system_instruction_mandates_overwrite_and_same_url_updates():
    from karry_agent.core import SYSTEM_INSTRUCTION
    assert "overwrite=True" in SYSTEM_INSTRUCTION
    assert "update_file" in SYSTEM_INSTRUCTION
    assert "同一URL" in SYSTEM_INSTRUCTION


def test_revision_in_same_session_reuses_filename_with_overwrite():
    from karry_agent.core import website_revision_context

    existing_filename = "site_" + "a" * 32 + ".html"
    updated_html = "<!doctype html><html lang='ja'><body><h1>修正版タイトル</h1><p>同一URLで更新された内容です。</p></body></html>"
    registry, prepare = registry_with_prepare()
    client, generator = fake_client(model_response(text_part(updated_html)))

    with website_revision_context(existing_filename, HTML):
        result = AgentCore(client=client, registry=registry).run("タイトルを修正して赤に変えて")

    assert result.status == "needs_user_action"
    assert prepare.call_count == 1
    assert prepare.call_args.kwargs["filename"] == existing_filename
    assert prepare.call_args.kwargs["overwrite"] is True
    assert HTML in generator.call_args.kwargs["contents"][0].parts[0].text


def test_explicit_new_page_request_does_not_overwrite_existing_filename():
    from karry_agent.core import website_revision_context

    existing_filename = "site_" + "b" * 32 + ".html"
    registry, prepare = registry_with_prepare()
    client, _ = fake_client(model_response(text_part(HTML)))

    with website_revision_context(existing_filename, HTML):
        result = AgentCore(client=client, registry=registry).run("別の新しいWebページを作成して")

    assert result.status == "needs_user_action"
    assert prepare.call_count == 1
    assert "filename" not in prepare.call_args.kwargs
    assert "overwrite" not in prepare.call_args.kwargs
