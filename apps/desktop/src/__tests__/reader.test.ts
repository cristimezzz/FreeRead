import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import type { Block } from "../api/ir";
import { createSseParser, type SseEvent } from "../api/sse";
import { selectionRange } from "../features/annotations/offsets";
import { buildTree } from "../features/library/CollectionTree";
import { formatAuthors, ItemList } from "../features/library/ItemList";
import { blockAt, buildPageIndex } from "../features/reader/locate";
import { renderTableHtml, splitPlaceholders } from "../features/reader/render";
import { ReflowView } from "../features/reader/ReflowView";
import { TableScroll } from "../features/reader/TableScroll";
import { themeVars } from "../app/theme";

const block = (id: string, page: number, bbox: [number, number, number, number], extra: Partial<Block> = {}): Block => ({
  id,
  type: "paragraph",
  order: 0,
  text: "",
  anchors: [{ page, bbox }],
  ...extra,
});

describe("SSE parser", () => {
  it("splits events across chunk boundaries, ignores comments, parses JSON", () => {
    const events: SseEvent[] = [];
    const feed = createSseParser((e) => events.push(e));
    feed('event: ready\ndata: {}\n\n: ping\n\nevent: translation\ndata: {"block_id":"b_0001",');
    expect(events).toEqual([{ event: "ready", data: {} }]);
    feed('"text":"译文"}\r\n\r\nevent: done\ndata: {}\n\n');
    expect(events.map((e) => e.event)).toEqual(["ready", "translation", "done"]);
    expect(events[1].data).toEqual({ block_id: "b_0001", text: "译文" });
  });
});

describe("locate", () => {
  const blocks = [
    block("b_0000", 0, [72, 72, 540, 120]),
    block("b_0001", 0, [300, 200, 540, 400], { type: "figure" }),
    block("b_0002", 0, [300, 380, 540, 400], { type: "caption" }), // 压在图上的图注
    { ...block("b_0003", 0, [72, 600, 290, 760]), anchors: [{ page: 0, bbox: [72, 600, 290, 760] as [number, number, number, number] }, { page: 1, bbox: [72, 60, 290, 100] as [number, number, number, number] }] },
  ];
  const index = buildPageIndex(blocks);

  it("prefers the smallest containing block", () => {
    expect(blockAt(index, 0, 400, 390)).toBe("b_0002");
    expect(blockAt(index, 0, 400, 300)).toBe("b_0001");
  });

  it("falls back to the nearest block within tolerance, and indexes every anchor", () => {
    expect(blockAt(index, 0, 100, 125)).toBe("b_0000");
    expect(blockAt(index, 0, 100, 160)).toBeNull();
    expect(blockAt(index, 1, 100, 80)).toBe("b_0003");
    expect(blockAt(index, 5, 0, 0)).toBeNull();
  });
});

describe("render", () => {
  it("renders a distant citation without mounting the intervening reflow blocks", () => {
    const root = document.createElement("div");
    root.innerHTML = renderToStaticMarkup(createElement(ReflowView, {
      doc: {
        schema_version: "0.1.0", doc_id: "d_long", meta: {},
        source: { pdf_sha256: "", page_count: 300, pages: [] },
        parser: { engine: "pymupdf", engine_version: "1", created_at: "2026-12-12T00:00:00Z" },
        blocks: Array.from({ length: 300 }, (_, index) =>
          block(`block${index}`, index, [0, 0, 200, 20], { text: `Page ${index}` })),
        assets: [],
      },
      mode: "off", fontSize: 17, located: "block299", scrollKey: 1,
      onLocate: vi.fn(), onVisible: vi.fn(), translations: {},
    }));
    expect(root.querySelector('[data-block-id="block299"]')?.textContent).toContain("Page 299");
    expect(root.querySelector('[data-block-id="block150"]')).toBeNull();
    expect(root.querySelectorAll("[data-block-id]").length).toBeLessThan(60);
  });

  it("maps math placeholders to latex and keeps unknown ones", () => {
    const segs = splitPlaceholders("Loss ⟦EQ1⟧ and ⟦CITE1⟧.", [{ key: "EQ1", kind: "math", latex: "\\alpha" }]);
    expect(segs).toEqual([
      { kind: "text", text: "Loss " },
      { kind: "math", latex: "\\alpha" },
      { kind: "text", text: " and " },
      { kind: "raw", key: "CITE1" },
      { kind: "text", text: "." },
    ]);
  });

  it("sanitizes table html and renders embedded math", () => {
    const html = renderTableHtml(
      '<table onclick="x()"><tr><td colspan="2" style="color:red">a<script>alert(1)</script></td><td><math>x^2</math></td></tr></table><img src=x onerror=alert(1)>',
    );
    // KaTeX 自己的输出带 style，所以只检查注入进来的东西被去掉了
    expect(html).not.toMatch(/<script|alert|onclick|onerror|color:red|<img/);
    expect(html).toContain('colspan="2"');
    expect(html).toContain("katex");
  });

  it("renders reflow formatting in both languages and preserves raw annotation offsets", () => {
    const text = "10<SUP>23<strong>⟦EQ1⟧</strong></SUP> and H<sub>2</sub>O";
    const literal = '<sup onclick="alert(1)">4</sup> <img src=x onerror="alert(1)"> <script>alert(1)</script> <em>';
    const paragraph = block("b_0001", 0, [0, 0, 200, 20], {
      text: `${text} ${literal}`,
      inlines: [{ key: "EQ1", kind: "math", latex: "x^2" }],
    });
    const start = text.indexOf("23");
    const end = text.indexOf(" and") + 2;
    const root = document.createElement("div");
    root.innerHTML = renderToStaticMarkup(createElement(ReflowView, {
      doc: {
        schema_version: "0.1.0", doc_id: "d_example", meta: {},
        source: { pdf_sha256: "", page_count: 1, pages: [] },
        parser: { engine: "mineru", engine_version: "1", created_at: "2026-11-25T00:00:00Z" },
        blocks: [paragraph, block("b_0002", 0, [0, 20, 200, 40], { type: "code", text: "<sup>code</sup>" })],
        assets: [],
      },
      mode: "side", fontSize: 17, located: null, scrollKey: 0,
      onLocate: vi.fn(), onVisible: vi.fn(),
      marks: { [paragraph.id]: [{ id: "a", start, end, color: "yellow", hasNote: false }] },
      translations: { [paragraph.id]: { status: "ok", text: "浓度 10<sup>3</sup>，H<sub>2</sub>O" } },
    }));

    const superscript = root.querySelector("p sup")!;
    const before = root.querySelector("p span")!;
    const inside = superscript.querySelector("mark")!;
    const after = root.querySelector("p > mark")!;
    expect(before.textContent).toBe("10");
    expect(inside.textContent).toBe("23");
    expect(after.textContent).toBe(" a");
    expect(superscript.querySelector("strong .katex")).not.toBeNull();
    expect(root.querySelector("p sub")?.textContent).toBe("2");
    expect(root.querySelector(".rf-translation sup")?.textContent).toBe("3");
    expect(root.querySelector(".rf-translation sub")?.textContent).toBe("2");
    expect(root.querySelector("p")?.textContent).toContain(literal);
    expect(root.querySelector("img, script, [onclick], [onerror], em")).toBeNull();
    expect(root.querySelector("pre")?.textContent).toBe("<sup>code</sup>");

    const range = document.createRange();
    range.setStart(inside.firstChild!, 1);
    range.setEnd(inside.firstChild!, 2);
    expect(selectionRange(root, range)).toEqual({ blockId: paragraph.id, start: start + 1, end: start + 2 });
    range.setStart(before.firstChild!, 1);
    range.setEnd(after.firstChild!, 2);
    expect(selectionRange(root, range)).toEqual({ blockId: paragraph.id, start: 1, end });
  });
});

describe("table scrolling", () => {
  it("drags only overflowing tables and preserves click-to-locate on ordinary clicks", async () => {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    const host = document.createElement("div");
    const root = createRoot(host);
    const locate = vi.fn();
    try {
      await act(() => root.render(createElement("div", { onClick: locate },
        createElement(TableScroll, { label: "Table 1", html: "<table><tbody><tr><td>Cell</td></tr></tbody></table>" }),
      )));
      const region = host.querySelector<HTMLElement>("[role=region]")!;
      expect(region.tabIndex).toBe(0);
      expect(region.getAttribute("aria-label")).toBe("Table 1");
      expect(region.querySelector("td")?.textContent).toBe("Cell");
      Object.defineProperties(region, {
        clientWidth: { value: 200 },
        clientHeight: { value: 100 },
        scrollWidth: { value: 400, configurable: true },
        setPointerCapture: { value: vi.fn() },
      });
      const pointer = (type: string, x: number, y = 20) => region.dispatchEvent(new PointerEvent(type, {
        bubbles: true, cancelable: true, pointerType: "mouse", pointerId: 1, clientX: x, clientY: y,
      }));

      pointer("pointerdown", 100);
      pointer("pointermove", 98); // movement below the drag threshold
      pointer("pointerup", 98);
      region.click();
      expect(locate).toHaveBeenCalledTimes(1);

      pointer("pointerdown", 100);
      pointer("pointermove", 55);
      pointer("pointerup", 55);
      pointer("lostpointercapture", 55);
      region.click();
      expect(region.scrollLeft).toBe(45);
      expect(locate).toHaveBeenCalledTimes(1);

      Object.defineProperty(region, "scrollWidth", { value: 200 });
      pointer("pointerdown", 100);
      pointer("pointermove", 40);
      pointer("pointerup", 40);
      region.click();
      expect(region.scrollLeft).toBe(45);
      expect(locate).toHaveBeenCalledTimes(2);
    } finally {
      await act(() => root.unmount());
      vi.unstubAllGlobals();
    }
  });
});

describe("library helpers", () => {
  it("marks a Zotero entry without a PDF", () => {
    const html = renderToStaticMarkup(createElement(ItemList, {
      onOpen: vi.fn(),
      items: [{
        id: "item",
        zotero_key: "ZOTERO",
        item_type: "journalArticle",
        title: "Metadata only",
        authors: [],
        year: null,
        venue: null,
        doi: null,
        status: "active",
        created_at: "2026-11-25T00:00:00Z",
        documents: [],
      }],
    }));
    expect(html).toContain("无 PDF");
  });

  it("builds a sorted collection tree from the flat list", () => {
    const tree = buildTree([
      { id: "c", zotero_key: null, name: "翻译", parent_id: "a", item_count: 1 },
      { id: "a", zotero_key: null, name: "Zoology", parent_id: null, item_count: 0 },
      { id: "b", zotero_key: null, name: "Biology", parent_id: null, item_count: 2 },
    ]);
    expect(tree.map((n) => n.c.id)).toEqual(["b", "a"]);
    expect(tree[1].children.map((n) => n.c.id)).toEqual(["c"]);
  });

  it("formats authors and skips editors", () => {
    expect(
      formatAuthors([
        { first: "Ashish", last: "Vaswani", type: "author" },
        { name: "Google Brain", type: "author" },
        { first: "E", last: "Ditor", type: "editor" },
      ]),
    ).toBe("Vaswani, Ashish; Google Brain");
  });
});

describe("theme", () => {
  it("only writes the accent, contrast overrides and graph colours", () => {
    const light = themeVars("#D97757", false, "standard");
    expect(light["--brand"]).toBe("#D97757");
    // 标准对比度不覆盖 shadcn 色阶
    expect(light["--muted-foreground"]).toBeUndefined();
    // 换强调色只影响 --brand
    expect(themeVars("#4F74B8", false, "standard")["--kg-line"]).toBe(light["--kg-line"]);
    // 提高对比度：辅助文字与分隔线加深，强调色文字混得更多
    const high = themeVars("#D97757", false, "high");
    expect(high["--muted-foreground"]).toBeDefined();
    expect(high["--border"]).toBeDefined();
    expect(high["--brand-ink"]).not.toBe(light["--brand-ink"]);
    expect(themeVars("#D97757", true, "standard")["--brand-soft"]).not.toBe(light["--brand-soft"]);
  });
});
