import * as React from 'react';

export interface Viewport {
  startMs: number;
  endMs: number;
}

export function clampViewport(
  next: Viewport,
  fullStartMs: number,
  fullEndMs: number,
  fullSpan: number,
  compact = false,
): Viewport {
  const minSpan = Math.max(1, fullSpan / 500);
  const maxSpan = compact ? fullSpan : fullSpan * 2;
  const span = Math.min(maxSpan, Math.max(minSpan, next.endMs - next.startMs));
  const low = compact ? fullStartMs : fullStartMs - fullSpan * 0.2;
  const high = compact ? fullEndMs : fullEndMs + fullSpan * 0.2;
  const start = Math.max(low, Math.min(high - span, next.startMs));
  return { startMs: start, endMs: start + span };
}

export function usePerfettoViewport(fullStartMs: number, fullEndMs: number, compact = false) {
  const [viewport, setViewport] = React.useState<Viewport | null>(null);
  const fullSpan = Math.max(1, fullEndMs - fullStartMs);
  const padding = compact ? 0 : fullSpan * 0.02;
  const effective: Viewport = viewport
    ? clampViewport(viewport, fullStartMs, fullEndMs, fullSpan, compact)
    : { startMs: fullStartMs - padding, endMs: fullEndMs + padding };

  React.useEffect(() => {
    setViewport((prev) =>
      prev ? clampViewport(prev, fullStartMs, fullEndMs, fullSpan, compact) : prev,
    );
  }, [compact, fullStartMs, fullEndMs, fullSpan]);

  const fit = React.useCallback(() => setViewport(null), []);

  const zoom = React.useCallback((factor: number, anchorRatio = 0.5) => {
    setViewport((prev) => {
      const base = prev
        ? clampViewport(prev, fullStartMs, fullEndMs, fullSpan, compact)
        : { startMs: fullStartMs - padding, endMs: fullEndMs + padding };
      const span = base.endMs - base.startMs;
      const nextSpan = span * factor;
      const anchor = base.startMs + span * anchorRatio;
      return clampViewport(
        { startMs: anchor - nextSpan * anchorRatio, endMs: anchor + nextSpan * (1 - anchorRatio) },
        fullStartMs, fullEndMs, fullSpan, compact,
      );
    });
  }, [fullStartMs, fullEndMs, fullSpan, padding, compact]);

  const panByMs = React.useCallback((deltaMs: number) => {
    setViewport((prev) => {
      const base = prev
        ? clampViewport(prev, fullStartMs, fullEndMs, fullSpan, compact)
        : { startMs: fullStartMs - padding, endMs: fullEndMs + padding };
      return clampViewport(
        { startMs: base.startMs + deltaMs, endMs: base.endMs + deltaMs },
        fullStartMs, fullEndMs, fullSpan, compact,
      );
    });
  }, [fullStartMs, fullEndMs, fullSpan, padding, compact]);

  const centerAtMs = React.useCallback((ms: number) => {
    setViewport((prev) => {
      const base = prev
        ? clampViewport(prev, fullStartMs, fullEndMs, fullSpan, compact)
        : { startMs: fullStartMs - padding, endMs: fullEndMs + padding };
      const span = base.endMs - base.startMs;
      return clampViewport(
        { startMs: ms - span / 2, endMs: ms + span / 2 },
        fullStartMs, fullEndMs, fullSpan, compact,
      );
    });
  }, [fullStartMs, fullEndMs, fullSpan, padding, compact]);

  const setRange = React.useCallback((startMs: number, endMs: number) => {
    const next = { startMs: Math.min(startMs, endMs), endMs: Math.max(startMs, endMs) };
    setViewport(clampViewport(next, fullStartMs, fullEndMs, fullSpan, compact));
  }, [fullStartMs, fullEndMs, fullSpan, compact]);

  const zoomPercent = Math.max(
    100,
    Math.round((fullSpan / Math.max(1, effective.endMs - effective.startMs)) * 100),
  );

  return { viewport: effective, fit, zoom, panByMs, centerAtMs, setRange, zoomPercent };
}

export function useDarkTheme(): boolean {
  const readDark = () => {
    const root = document.documentElement;
    return root.getAttribute('data-theme') === 'dark' || root.classList.contains('dark');
  };
  const [dark, setDark] = React.useState(readDark);
  React.useEffect(() => {
    const observer = new MutationObserver(() => setDark(readDark()));
    observer.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ['data-theme', 'class'],
    });
    return () => observer.disconnect();
  }, []);
  return dark;
}
