"""在临时库中对照 Release 前端与打包的 sidecar，输出逐次绘制耗时和进程树 RSS。"""

import argparse
import json
import secrets
import sqlite3
import subprocess
import threading
import time
from contextlib import ExitStack
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import psutil
import pymupdf
from playwright.sync_api import sync_playwright

PAGES = (10, 50, 300)
API = "http://127.0.0.1:8765"


def size(root: Path) -> int:
    return sum(
        path.stat().st_size for path in root.rglob("*") if path.is_file() and not path.is_symlink()
    )


def prepare(client, root, semantic):
    settings = client.get("/settings").raise_for_status().json()
    if semantic:
        settings["embedding"]["local_model"] = "e5-small-v2"
    client.put("/settings", json=settings | {"onboarding_done": True}).raise_for_status()
    with sqlite3.connect(root / "freeread.db") as database:
        database.executemany(
            "INSERT INTO items(id,item_type,title,authors,extra,status,created_at,updated_at) "
            "VALUES (?,'article',?,?,'{}','active','2020','2020')",
            (
                (
                    str(num),
                    f"中文研究 Title{num:05}",
                    json.dumps([{"lastName": f"作者{num:05}"}]),
                )
                for num in range(10000)
            ),
        )
        database.executemany(
            "INSERT INTO blocks_fts_source(doc_id,block_id,text) VALUES (?,?,?)",
            ((str(num // 16), str(num), "analysis example 研究") for num in range(160000)),
        )
    ids = {}
    with pymupdf.open() as scan:
        scan_page = scan.new_page()
        scan_page.insert_text((40, 70), "Scanned page")
        image = scan_page.get_pixmap().tobytes()
    for count in (10,) if semantic else PAGES:
        path = root / f"Paper{count}.pdf"
        with pymupdf.open() as pdf:
            for number in range(count):
                page = pdf.new_page(width=640 if number % 4 else 620)
                if number % 9 == 8:
                    page.insert_image(page.rect, stream=image)
                    continue
                for left in (30, 320):
                    for line in range(8):
                        page.insert_text(
                            (left, 60 + 70 * line),
                            f"Analysis of sample{number * 8 + line:04} in volume {count}.\n"
                            "Measurements and results. E = mc²",
                        )
                page.draw_rect((50, 630, 200, 720), fill=(0.2, 0.6, 0.7))
                page.insert_text((50, 750), "Figure 1. Example")
            pdf.save(path, no_new_id=True)
        item = (
            client.post("/library/import-file", json={"path": str(path)})
            .raise_for_status()
            .json()["item"]
        )
        ids[count] = item["id"]
    for _ in range(600):
        items = (
            client.get("/library/items", params={"limit": len(ids)})
            .raise_for_status()
            .json()["items"]
        )
        if all(item["documents"][0]["parse_status"] == "ready" for item in items):
            if semantic and client.get("/embedding/status").json()["docs_embedded"] != 1:
                time.sleep(0.2)
                continue
            doc_id = items[0]["documents"][0]["doc_id"]
            crop = client.get(
                f"/documents/{doc_id}/figure-crop",
                params={"page": 0, "x0": 50, "y0": 630, "x1": 200, "y1": 720},
            ).raise_for_status()
            assert crop.content.startswith(b"\x89PNG")
            return ids
        time.sleep(0.2)
    raise RuntimeError("解析超时")


class Static(SimpleHTTPRequestHandler):
    def log_message(self, *_):
        pass


def rss():
    memory = 0
    for process in psutil.Process().children(recursive=True):
        try:
            memory += process.memory_info().rss
        except psutil.NoSuchProcess:
            pass
    return memory


def measure(page, ids, runs, output, semantic):
    def record(name, action, ready):
        samples = []
        stopped = threading.Event()

        def sample():
            while not stopped.wait(0.025):
                samples.append(rss())

        sampler = threading.Thread(target=sample, daemon=True)
        sampler.start()
        duration = page.evaluate(f"""async () => {{
          const start = performance.now();
          {action}
          const frame = () => new Promise(resolve => requestAnimationFrame(resolve));
          while (!({ready})) {{
            if (performance.now() - start > 10000) throw Error('{name} timeout');
            await frame();
          }}
          await frame();
          return Math.round((performance.now() - start) * 10) / 10;
        }}""")
        stopped.set()
        sampler.join()
        samples.append(rss())
        output.setdefault(name, []).append([duration, max(samples)])

    def search(name, label, value, ready):
        record(
            name,
            f"""
            const input = document.querySelector('input[aria-label="{label}"]');
            Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, '{value}');
            input.dispatchEvent(new Event('input', {{bubbles:true}}));
        """,
            ready,
        )

    def open_doc(count, name):
        button = f'button[data-item-id="{ids[count]}"]'
        page.wait_for_selector(button)
        record(
            f"{name}_{count}",
            f"document.querySelector('{button}').click();",
            """document.querySelector('.pdf-page canvas')?.width > 300 &&
               document.querySelector('.reflow [data-block-id]')?.innerText.trim().length""",
        )

    def back():
        page.locator('[aria-label="返回文献库"]').evaluate("button => button.click()")

    for run in range(runs):
        page.goto("http://localhost:1420/")
        if semantic:
            open_doc(10, "semantic_open")
            page.keyboard.press("Control+f")
            field = page.locator('input[aria-label="搜索本文"]')
            field.wait_for()
            for kind in ("first", "repeat"):
                search(
                    f"semantic_{kind}",
                    "搜索本文",
                    f"methodology{run}",
                    "document.querySelector('ol')?.innerText.includes('语义相关')",
                )
                field.fill("")
                page.wait_for_selector("ol li", state="detached")
            continue
        for count in PAGES:
            open_doc(count, "first")
            back()
            open_doc(count, "repeat")
            back()
        for count in PAGES:
            open_doc(count, "switch")
            if count == 10:
                page.keyboard.press("Control+f")
                page.wait_for_selector('input[aria-label="搜索本文"]')
                for kind, word in [
                    ("first", f"sample{run % 60:04}"),
                    ("common", "analysis"),
                    ("repeat", f"sample{run % 60:04}"),
                    ("empty", "missingresult"),
                ]:
                    ready = (
                        f"document.querySelector('ol mark')?.textContent.toLowerCase() === '{word}'"
                        if kind != "empty"
                        else "document.body.innerText.includes('没有找到相关内容')"
                    )
                    search(f"document_{kind}", "搜索本文", word, ready)
            back()
        page.wait_for_selector("button[data-item-id]")
        for kind, term, num in [
            ("title", "Title", run),
            ("author", "作者", run + 1),
            ("repeat", "Title", run),
            ("short", "研究", 9999),
        ]:
            value = term if kind == "short" else f"{term}{num:05}"
            search(
                f"library_{kind}",
                "搜索文献",
                value,
                f"""document.querySelector('button[data-item-id]')?.dataset.itemId === '{num}'""",
            )
        search(
            "library_empty",
            "搜索文献",
            "missingresult",
            "document.body.innerText.includes('没有匹配的文献')",
        )
        print(run + 1, flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("desktop", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--runs", type=int, default=30)
    parser.add_argument("--inference", type=Path)
    parser.add_argument("--check-jump", action="store_true")
    args = parser.parse_args()
    app = args.desktop / "src-tauri/target/release/bundle/macos/FreeRead.app"
    binary = app / "Contents/Resources/freeread-core/freeread-core"
    token = secrets.token_hex(24)
    with ExitStack() as stack:
        root = Path(stack.enter_context(TemporaryDirectory()))
        if args.inference:
            for folder in ("engines", "models"):
                (root / folder).symlink_to(
                    (args.inference / folder).resolve(), target_is_directory=True
                )
        proc = stack.enter_context(
            subprocess.Popen(
                [binary, "--data-dir", root, "--token", token],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        )
        stack.callback(proc.terminate)
        client = stack.enter_context(
            httpx.Client(base_url=API, headers={"X-FreeRead-Token": token}, trust_env=False)
        )
        for _ in range(200):
            if proc.poll() is not None:
                raise RuntimeError("sidecar 启动失败")
            try:
                client.get("/health").raise_for_status()
                break
            except httpx.ConnectError:
                time.sleep(0.1)
        ids = prepare(client, root, bool(args.inference))
        server = stack.enter_context(
            ThreadingHTTPServer(
                ("127.0.0.1", 1420), partial(Static, directory=args.desktop / "dist")
            )
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        stack.callback(server.shutdown)
        browser = stack.enter_context(sync_playwright()).chromium.launch(channel="chrome")
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1360, "height": 860})
        page.add_init_script(f"""const original = window.fetch;
            window.fetch = (input, init) => {{
              const request = new Request(input, init);
              if (new URL(request.url).origin === '{API}') request.headers.set('X-FreeRead-Token', '{token}');
              return original(request);
            }};""")
        output = {"bytes": size(app), "chrome": browser.version, "samples": {}}
        if args.check_jump:
            page.goto("http://localhost:1420/")
            page.locator(f'button[data-item-id="{ids[300]}"]').click()
            page.wait_for_selector(".reflow [data-block-id]")
            page.keyboard.press("Control+f")
            page.locator('input[aria-label="搜索本文"]').fill("sample2392")
            page.locator("ol mark").first.click()
            page.wait_for_function("""() => {
                const target = document.querySelector('.reflow .located');
                const pdf = document.querySelector('[data-page="299"] .pdf-highlight');
                return [target, pdf].every(el => el && el.getBoundingClientRect().top > 0 &&
                    el.getBoundingClientRect().top < innerHeight);
            }""")
            assert page.locator(".reflow [data-block-id]").count() < 100
            return
        measure(page, ids, args.runs, output["samples"], bool(args.inference))
        if args.inference:
            output["inference_bytes"] = size(args.inference)
        args.output.write_text(json.dumps(output, indent=1))


if __name__ == "__main__":
    main()
