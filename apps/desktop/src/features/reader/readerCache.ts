import type { PDFDocumentLoadingTask } from "pdfjs-dist";
import { api, rawFetch, unwrap } from "../../api/client";
import type { Document } from "../../api/ir";
import type { DocumentStatus } from "../../app/store";
import { buildPageIndex } from "./locate";

const LIMIT = 128 * 1024 * 1024;
const entries = new Map<string, ReaderEntry>();

function trim() {
  let total = [...entries.values()].reduce((sum, entry) => sum + entry.bytes, 0);
  for (const entry of entries.values()) {
    if (entries.size <= 3 && total <= LIMIT) break;
    if (entry.active) continue;
    total -= entry.bytes;
    invalidateReader(entry.id);
  }
}

export function invalidateReader(id?: string) {
  for (const entry of entries.values()) {
    if (id && id !== entry.id) continue;
    entries.delete(entry.id);
    if (!entry.active) entry.dispose();
  }
}

export function readerEntry(id: string) {
  return entries.get(id) ?? new ReaderEntry(id);
}

export class ReaderEntry {
  active = false;
  status: DocumentStatus | null = null;
  doc: Document | null = null;
  parseKey: string | null = null;
  index = buildPageIndex([]);
  pdf?: PDFDocumentLoadingTask;
  sizes: { width: number; height: number }[] = [];
  bitmap?: HTMLCanvasElement;
  pdfBytes = 0;
  private irBytes = 0;
  private requests = new Map<string, Promise<unknown>>();

  constructor(readonly id: string) {}

  get bytes() {
    return this.pdfBytes + this.irBytes + (this.bitmap ? this.bitmap.width * this.bitmap.height * 4 : 0);
  }

  attach() {
    this.active = true;
    entries.delete(this.id);
    entries.set(this.id, this);
    trim();
    return () => {
      this.active = false;
      if (entries.get(this.id) !== this) this.dispose();
      trim();
    };
  }

  dispose() {
    if (this.bitmap) this.bitmap.width = this.bitmap.height = 0;
    this.bitmap = undefined;
    void this.pdf?.destroy().catch(() => {});
    this.pdf = undefined;
    this.doc = null;
    this.index.clear();
    this.parseKey = null;
  }

  private request<T>(key: string, start: () => Promise<T>): Promise<T> {
    const existing = this.requests.get(key);
    if (existing) return existing as Promise<T>;
    const pending = start().finally(() => this.requests.delete(key));
    this.requests.set(key, pending);
    return pending;
  }

  readStatus(key: string) {
    return this.request(`status:${key}`, async () =>
      unwrap(await api().GET("/documents/{doc_id}", { params: { path: { doc_id: this.id } } })),
    );
  }

  readDocument(key: string) {
    return this.request(`ir:${key}`, async () => {
      const response = await rawFetch(`/documents/${this.id}/ir`, { cache: "no-cache" });
      const bytes = await response.arrayBuffer();
      return { doc: JSON.parse(new TextDecoder().decode(bytes)) as Document, size: bytes.byteLength };
    });
  }

  saveDocument(key: string, doc: Document, size: number) {
    this.parseKey = key;
    this.doc = doc;
    this.index = buildPageIndex(doc.blocks);
    this.irBytes = size + [...this.index.values()].reduce((sum, page) => sum + page.length * 48, 0);
    trim();
  }

  updatePdfSize(size: number) {
    this.pdfBytes = size;
    trim();
  }

  saveBitmap(canvas: HTMLCanvasElement) {
    if (this.bitmap) this.bitmap.width = this.bitmap.height = 0;
    this.bitmap = canvas;
    trim();
  }
}
