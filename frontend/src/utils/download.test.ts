import { afterEach, describe, expect, it, vi } from "vitest";

import { downloadTextFile } from "./download";

// jsdom has no object URLs: the browser's are stood in for, then removed again.
const createObjectURL = vi.fn<(blob: Blob) => string>(() => "blob:report");
const revokeObjectURL = vi.fn<(url: string) => void>();

afterEach(() => {
  vi.restoreAllMocks();
  Reflect.deleteProperty(URL, "createObjectURL");
  Reflect.deleteProperty(URL, "revokeObjectURL");
});

describe("downloadTextFile", () => {
  it("saves UTF-8 text under the given name through a temporary link, then releases it", async () => {
    vi.useFakeTimers();
    Object.assign(URL, { createObjectURL, revokeObjectURL });
    const clicked: { download: string; href: string; attached: boolean }[] = [];
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (
      this: HTMLAnchorElement,
    ) {
      clicked.push({ download: this.download, href: this.href, attached: this.isConnected });
    });

    downloadTextFile("извештај.md", "# Извештај\n");

    expect(clicked).toEqual([{ download: "извештај.md", href: "blob:report", attached: true }]);
    expect(document.querySelector("a[download]")).toBeNull(); // the link is gone again
    expect(revokeObjectURL).not.toHaveBeenCalled();
    vi.advanceTimersByTime(10_000);
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:report");

    vi.useRealTimers();
    const blob = createObjectURL.mock.calls[0]?.[0] as Blob;
    expect(blob.type).toBe("text/markdown;charset=utf-8");
    expect(new TextDecoder("utf-8").decode(await blob.arrayBuffer())).toBe("# Извештај\n");
  });
});
