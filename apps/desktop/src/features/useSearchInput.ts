import { useEffect, useRef, useState } from "react";

export function useSearchInput(cached: (term: string) => boolean) {
  const [query, setQuery] = useState("");
  const [term, setTerm] = useState("");
  const [composing, setComposing] = useState(false);
  const previous = useRef(0);
  const timer = useRef<number | undefined>(undefined);
  const trimmed = query.trim();
  const immediate = !trimmed || cached(trimmed);
  useEffect(() => {
    if (composing || term === trimmed) return;
    const now = performance.now();
    const delay = now - previous.current < 100 ? 35 : 12;
    previous.current = now;
    if (immediate) setTerm(trimmed);
    else timer.current = window.setTimeout(() => setTerm(trimmed), delay);
    return () => clearTimeout(timer.current);
  }, [composing, trimmed, term, immediate]);

  const submit = () => {
    if (composing) return;
    clearTimeout(timer.current);
    setTerm(trimmed);
  };
  const input = {
    value: query,
    onChange: (event: React.ChangeEvent<HTMLInputElement>) => setQuery(event.currentTarget.value),
    onCompositionStart: () => setComposing(true),
    onCompositionEnd: (event: React.CompositionEvent<HTMLInputElement>) => {
      setQuery(event.currentTarget.value);
      setComposing(false);
    },
  };
  return { query, setQuery, term, pending: composing || trimmed !== term, input, submit };
}

export function remember<T>(cache: Map<string, T>, key: string, result: T) {
  cache.delete(key);
  cache.set(key, result);
  if (cache.size > 16) cache.delete(cache.keys().next().value!);
}
