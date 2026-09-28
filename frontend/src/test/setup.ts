import "@testing-library/jest-dom/vitest";
import { cleanup } from "@testing-library/react";
import { cloneElement, createElement, isValidElement } from "react";
import type { ReactElement, ReactNode } from "react";
import { afterEach, vi } from "vitest";

import { clearSession } from "../auth/tokenStore";

// jsdom has no layout engine: charts need a ResizeObserver to exist.
class ResizeObserverStub {
  observe() {}
  unobserve() {}
  disconnect() {}
}
vi.stubGlobal("ResizeObserver", ResizeObserverStub);

// ResponsiveContainer measures its parent (0×0 in jsdom): give charts a fixed size instead.
vi.mock("recharts", async (importOriginal) => {
  const original = await importOriginal<typeof import("recharts")>();
  const FixedContainer = ({ children }: { children?: ReactNode }) =>
    createElement(
      "div",
      { className: "recharts-responsive-container" },
      isValidElement(children)
        ? cloneElement(children as ReactElement<{ width?: number; height?: number }>, {
            width: 800,
            height: 320,
          })
        : children,
    );
  return { ...original, ResponsiveContainer: FixedContainer };
});

afterEach(() => {
  cleanup();
  clearSession();
  window.sessionStorage.clear();
  vi.useRealTimers();
});
