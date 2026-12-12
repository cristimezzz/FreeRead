import { afterEach, expect, it, vi } from "vitest";
import { invalidateReader, readerEntry } from "../features/reader/readerCache";
import { rawFetch } from "../api/client";

vi.mock("../api/client", () => ({ rawFetch: vi.fn() }));
afterEach(() => invalidateReader());

it("evicts the least recently opened reader and releases its bitmap and worker", () => {
  const first = readerEntry("a");
  const second = readerEntry("b");
  const destroy = vi.fn().mockResolvedValue(undefined);
  second.pdf = { destroy } as unknown as typeof second.pdf;
  const bitmap = document.createElement("canvas");
  second.saveBitmap(bitmap);
  for (const entry of [first, second, readerEntry("c"), first, readerEntry("d")]) entry.attach()();
  expect(readerEntry("a")).toBe(first);
  expect(readerEntry("b")).not.toBe(second);
  expect(destroy).toHaveBeenCalledOnce();
  expect(bitmap.width).toBe(0);
});

it("keeps an oversized document readable until the reader closes", () => {
  const entry = readerEntry("large");
  const release = entry.attach();
  entry.updatePdfSize(129 * 1024 * 1024);
  expect(readerEntry("large")).toBe(entry);
  release();
  expect(readerEntry("large")).not.toBe(entry);
});

it("shares in-flight IR requests for one version and reloads after invalidation", async () => {
  vi.mocked(rawFetch).mockImplementation(async () => new Response('{"blocks":[]}'));
  const entry = readerEntry("same");
  const release = entry.attach();
  const first = entry.readDocument("v1");
  expect(entry.readDocument("v1")).toBe(first);
  const { doc, size } = await first;
  entry.saveDocument("v1", doc, size);
  release();
  expect(readerEntry("same").doc).toBe(doc);
  invalidateReader("same");
  await readerEntry("same").readDocument("v2");
  expect(rawFetch).toHaveBeenCalledTimes(2);
});
