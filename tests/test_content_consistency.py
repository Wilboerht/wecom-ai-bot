"""内容一致性回归：知识库禁语、护理油状态、链接占位与短链检查脚本。"""

import json
import re
from pathlib import Path

from src.compliance import sanitize_reply
from src.links import load_links, shorten_text

ROOT = Path(__file__).resolve().parent.parent
KNOWLEDGE_FILES = [ROOT / "knowledge.txt", ROOT / "knowledge_skincare.txt"]
PROMPT_FILES = [ROOT / "prompts" / "brand_cs.txt", ROOT / "prompts" / "skincare_advisor.txt"]
_URL_RE = re.compile(r"https?://[^\s\],，。）)】\]]+")


class TestKnowledgeCompliance:
    def test_knowledge_has_no_banned_words_outside_banned_list(self):
        for path in KNOWLEDGE_FILES:
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if not line.strip() or line.lstrip().startswith("#") or "禁用" in line:
                    continue
                _, hits = sanitize_reply(line)
                assert not hits, f"{path.name}:{lineno} 命中禁语 {hits}: {line}"

    def test_oil_is_not_marked_upcoming(self):
        for path in KNOWLEDGE_FILES:
            text = path.read_text(encoding="utf-8")
            assert "即将上市" not in text, f"{path.name} 仍有即将上市"

    def test_service_hours_not_hardcoded(self):
        for path in KNOWLEDGE_FILES:
            text = path.read_text(encoding="utf-8")
            assert "10:00-20:00" not in text, f"{path.name} 仍硬编码服务时间"


class TestKnowledgeStructure:
    def test_product_faq_sections_consistent(self):
        import re

        pattern = re.compile(r"^#\s*-{2,}\s*产品FAQ[:：]\s*(.+?)\s*-{2,}\s*$")
        names = []
        for path in KNOWLEDGE_FILES:
            section_names = [
                match.group(1).strip()
                for line in path.read_text(encoding="utf-8").splitlines()
                if (match := pattern.match(line))
            ]
            names.append(section_names)
        assert names[0] == names[1]
        assert len(names[0]) == 9


class TestLinks:
    def test_oil_links_exist(self):
        links = json.loads((ROOT / "links.json").read_text(encoding="utf-8"))
        for code in ("oil-dy", "oil-xhs", "oil-tm"):
            assert code in links
            assert links[code].startswith("https://")

    def test_content_urls_survive_strip_unknown(self):
        """知识库/prompt 中出现的 URL 不能被输出清洗静默删掉。

        历史回归：strip_unknown 白名单漏掉 advisor.nihplod.cn / ba.nihplod.cn，
        导致护肤顾问测肤链接、品牌渠道验真链接从回复中消失。
        """
        load_links(str(ROOT / "links.json"))
        urls = set()
        for path in [*KNOWLEDGE_FILES, *PROMPT_FILES]:
            urls.update(_URL_RE.findall(path.read_text(encoding="utf-8")))
        assert urls
        for url in urls:
            out = shorten_text(f"链接 {url} 结束", strip_unknown=True)
            assert out != "链接  结束", f"{url} 被 strip_unknown 删除"
