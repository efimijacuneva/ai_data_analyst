// A file the browser saves, built in memory: no server round trip, nothing rendered as HTML.

const RELEASE_AFTER_MS = 10_000; // the object URL lives until the browser has read the file

export function downloadTextFile(
  filename: string,
  text: string,
  type = "text/markdown;charset=utf-8",
): void {
  const url = URL.createObjectURL(new Blob([text], { type })); // a string Blob is UTF-8
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.rel = "noopener";
  document.body.append(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), RELEASE_AFTER_MS);
}
