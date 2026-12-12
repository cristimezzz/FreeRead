import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { useSearchInput } from "../features/useSearchInput";

it("waits during composition and bypasses scheduling on Enter or a cache hit", () => {
  vi.useFakeTimers();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const host = document.createElement("div");
  const root = createRoot(host);
  function Search() {
    const { term, input, submit } = useSearchInput((query) => query === "缓存");
    return createElement("input", {
      ...input,
      "data-term": term,
      onKeyDown: (event: React.KeyboardEvent) => { if (event.key === "Enter") submit(); },
    });
  }
  try {
    act(() => root.render(createElement(Search)));
    const field = host.querySelector("input")!;
    const enter = () => act(() => { field.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true })); });
    const type = (value: string) => act(() => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(field, value);
      field.dispatchEvent(new Event("input", { bubbles: true }));
    });
    act(() => { field.dispatchEvent(new CompositionEvent("compositionstart", { bubbles: true })); });
    type("zhong");
    enter();
    act(() => { vi.advanceTimersByTime(500); });
    expect(field.dataset.term).toBe("");
    type("中文");
    act(() => { field.dispatchEvent(new CompositionEvent("compositionend", { bubbles: true })); });
    enter();
    expect(field.dataset.term).toBe("中文");
    type("缓存");
    expect(field.dataset.term).toBe("缓存");
    type("old");
    type("new");
    act(() => { vi.advanceTimersByTime(40); });
    expect(field.dataset.term).toBe("new");
  } finally {
    act(() => root.unmount());
    vi.useRealTimers();
    vi.unstubAllGlobals();
  }
});
