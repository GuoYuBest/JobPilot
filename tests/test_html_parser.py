"""通用 HTML 解析只使用内联的虚构页面。"""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from backend.config import LoggingSettings
from backend.logger import configure_logging, request_context, shutdown_logging
from backend.parser import ContentBlock, parse_html


def test_complete_page_prefers_metadata_without_replacing_the_visible_body() -> None:
    page = parse_html(
        """
        <html><head><title>示例招聘</title>
        <script type="application/ld+json; charset=utf-8">
          {"@context":"https://schema.org","@graph":[
            {"@type":"Organization","name":"示例企业"},
            {"@type":["Thing","https://schema.org/JobPosting"],"title":"部署工程师",
             "description":"摘要","hiringOrganization":{"name":"示例企业"}}
          ]}
        </script></head><body>
        <header>站点标题</header>
        <div role="main"><main><article><header><h1>工程师</h1></header>
        <h2>职责</h2><p>部署<b>智能</b>系统&nbsp;&amp; 提供支持<br>面向客户</p>
        <h2>条件</h2>
        <ol start="3"><li><p>熟悉 Python</p><ul><li>熟悉测试</li></ul></li>
          <li value="7">会写文档</li><li>善于沟通</li></ol>
        <p>附注</p><p>附注</p>
        </article></main></div>
        <p>外部推荐</p></body></html>
        """,
        source_url="https://example.org/jobs/42",
    )
    assert page.page_type == "job_posting"
    assert page.method == "main"
    assert page.title == "部署工程师"
    assert page.warnings == ()
    assert page.text == (
        "工程师\n职责\n部署智能系统 & 提供支持\n面向客户\n条件\n熟悉 Python\n"
        "熟悉测试\n会写文档\n善于沟通\n附注\n附注"
    )
    assert page.markdown == (
        "# 工程师\n\n## 职责\n\n部署智能系统 &amp; 提供支持  \n面向客户\n\n## 条件\n\n"
        "3. 熟悉 Python\n    - 熟悉测试\n7. 会写文档\n8. 善于沟通\n\n附注\n\n附注"
    )
    result = json.loads(page.model_dump_json())
    assert result["source_url"] == "https://example.org/jobs/42"
    assert result["text"] == page.text and result["markdown"] == page.markdown
    assert result["blocks"][5] == {
        "kind": "list_item",
        "text": "熟悉测试",
        "level": 2,
        "number": None,
    }
    assert result["json_ld"][0]["@graph"][1]["description"] == "摘要"
    assert "baseSalary" not in result["json_ld"][0]["@graph"][1]


def test_body_removes_noise_but_keeps_inline_text_entities_and_table_cells() -> None:
    page = parse_html(
        """
        <head><title>  使用   指南 </title><style>样式</style></head>
        <body><header>菜单</header><nav>导航</nav><aside>侧栏</aside>
        <script>不执行</script><noscript>备用文字</noscript><template>不可见</template>
        <div class="ad"><span>广告</span></div><div id="breadcrumbs">面包屑</div>
        <div hidden>隐藏</div><p aria-hidden="true">隐藏</p>
        <span style="color:blue;DISPLAY: none !important;">隐藏</span>
        <div role="navigation">菜单</div><form><button>提交</button></form>
        <!--注释--><p class="address">版本<strong>号</strong> 2.0
        <em>Start</em>
        <a href="https://example.org/private">here</a>。</p>
        <table><tr><th>项目</th><td>A</td></tr><tr><td>代号</td><td>B</td></tr></table>
        <footer>版权</footer></body>
        """
    )
    assert page.page_type == "generic" and page.method == "body"
    assert page.title == "使用 指南"
    assert page.text == "版本号 2.0 Start here。\n项目 A\n代号 B"
    assert page.json_ld == () and page.source_url is None


def test_multiple_articles_and_nested_sections_are_not_duplicated() -> None:
    page = parse_html(
        "<main hidden>旧文</main><article>第一章<article><h3>小节</h3>内容</article>"
        "</article><article><p>第二章<p>末段</article>推荐"
    )
    assert page.page_type == "article" and page.method == "article"
    assert page.text == "第一章\n小节\n内容\n第二章\n末段"
    assert page.markdown == "第一章\n\n### 小节\n\n内容\n\n第二章\n\n末段"


def test_markdown_treats_page_text_as_data_and_preserves_code_indentation() -> None:
    page = parse_html(
        "<p>&lt;script&gt; ![图](https://example.org/) **文本**</p>"
        "<pre><code>def f():\n    return '```'</code></pre>"
    )
    assert page.markdown == (
        "&lt;script&gt; !\\[图\\](https://example.org/) \\*\\*文本\\*\\*\n\n"
        "````\ndef f():\n    return '```'\n````"
    )


def test_json_ld_only_page_cleans_description_and_does_not_follow_references() -> None:
    html = """
        <script src="https://example.org/not-loaded.js"></script>
        <script type="APPLICATION/LD+JSON">
          [{"@context":"https://example.org/context","@type":"WebPage","mainEntity":{
            "@type":"JobPosting","title":"开发",
            "description":"<div><h2>职责</h2><p>实现模块</p><aside>推荐</aside></div>"
          }}]
        </script>
        <body><h1>开发岗位</h1></body>
        """
    with patch("socket.socket.connect", side_effect=AssertionError("禁止联网")):
        page = parse_html(html)
    assert (page.page_type, page.method, page.title) == ("job_posting", "json_ld", "开发")
    assert page.text == "开发岗位\n职责\n实现模块"
    assert page.warnings == ()


def test_multiple_jobs_kept_separate_instead_of_choosing_one() -> None:
    page = parse_html(
        """
        <script type="application/ld+json">[
          {"@type":"JobPosting","title":"A","description":"正文一"},
          {"@type":"JobPosting","title":"B","description":"正文二"}
        ]</script>
        """
    )
    assert page.page_type == "job_list" and page.title is None
    assert page.method == "empty" and page.text == page.markdown == ""
    assert [node["title"] for node in page.json_ld] == ["A", "B"]
    assert page.warnings == ("no_content",)


@pytest.mark.parametrize(
    "broken", ["{", "false", '{"score":NaN}', '{"score":1e999}', r'{"title":"\udd01"}', ""]
)
def test_broken_json_ld_does_not_discard_other_evidence(broken: str) -> None:
    page = parse_html(
        f'<script type="application/ld+json">{broken}</script>'
        '<script type="application/ld+json">'
        '{"@type":"TechArticle","headline":"入门","articleBody":"简版"}</script>'
        "<p>原文完整保留</p>"
    )
    assert page.warnings == ("invalid_json_ld",)
    assert len(page.json_ld) == 1
    assert page.title == "入门" and page.page_type == "article"
    assert page.text == "原文完整保留" and page.method == "body"
    assert json.loads(page.model_dump_json())["text"] == page.text


def test_article_body_preserves_code_indentation_when_visible_body_is_absent() -> None:
    page = parse_html(
        '<script type="application/ld+json">'
        '{"@type":"Article","articleBody":"<pre>if a:\\n    b()</pre>"}</script>'
    )
    assert page.method == "json_ld" and page.text == "if a:\n    b()"


def test_deep_layout_and_form_wrapper_preserve_content() -> None:
    html = "<form><h1>页标题</h1><article>" + "<div>" * 1200
    html += "最深段落" + "</div>" * 1200 + "<p>末段</p></article></form>"
    page = parse_html(html)
    assert page.title == "页标题"
    assert page.text == "最深段落\n末段"


def test_empty_shell_has_explicit_diagnostic() -> None:
    page = parse_html("<title>加载中</title><nav>导航</nav><script>load()</script>")
    assert (page.method, page.page_type, page.title) == ("empty", "unknown", "加载中")
    assert page.blocks == () and page.warnings == ("no_content",)


def test_main_heading_precedes_site_heading_and_is_not_repeated_by_fallback() -> None:
    page = parse_html(
        '<script type="application/ld+json">'
        '{"@type":"WebPage","description":"<h1>示例标题</h1><p>示例正文</p>"}</script>'
        "<header><h1>网站名称</h1></header><main><h1>示例标题</h1></main>"
    )
    assert page.title == "示例标题"
    assert page.text == "示例标题\n示例正文"
    assert page.method == "json_ld"


@pytest.mark.parametrize("html", ["", " \n", b"wrong", None])
def test_invalid_html_is_rejected(html: object) -> None:
    with pytest.raises(ValueError):
        parse_html(html)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "source",
    [
        "file:///demo",
        "/relative",
        "https://demo@example.org/a",
        "https://example.org/?secret=private",
        "https://example.org/#key",
    ],
)
def test_reject_unsafe_source_without_echoing_input(source: str) -> None:
    with pytest.raises(ValidationError) as error:
        parse_html("<p>文档</p>", source_url=source)
    assert source not in str(error.value)


def test_invalid_content_block_shape_rejected() -> None:
    with pytest.raises(ValidationError):
        ContentBlock(kind="heading", text="标题", level=7)
    with pytest.raises(ValidationError):
        ContentBlock(kind="paragraph", text=" ", number=1)


def test_concurrent_pages_do_not_share_state() -> None:
    samples = [f"<article><p>第{index}页</p></article>" for index in range(12)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        pages = list(pool.map(parse_html, samples))
    assert [page.text for page in pages] == [f"第{index}页" for index in range(12)]


def test_log_levels_and_error_redaction(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging(LoggingSettings(directory=tmp_path))
    try:
        with request_context("html-demo"):
            parse_html(
                '<script type="application/ld+json">内部样例</script><p>私有正文</p>',
                source_url="https://example.org/private-page",
            )
            with pytest.raises(ValueError):
                parse_html(" ")
            with patch(
                "backend.parser.html_parser.BeautifulSoup", side_effect=RuntimeError("外部错误")
            ):
                with pytest.raises(RuntimeError):
                    parse_html("<p>样例</p>")
    finally:
        shutdown_logging()
    for output in (capsys.readouterr().err, (tmp_path / "jobpilot.log").read_text("utf-8")):
        assert "request_id=html-demo" in output and "耗时" in output
        assert "INFO" in output and "内容块数=1" in output
        assert "WARNING" in output and output.count("ERROR") == 1
        assert output.count("异常调用栈 RuntimeError") == 1
        assert not any(s in output for s in ["内部样例", "私有正文", "private-page", "外部错误"])
