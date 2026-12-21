// End-to-end smoke test of the web UI against the running stack, in a real browser.
// Not part of the unit tests; run it in the official Playwright container (see README.md):
//
//   docker run --rm --network ai-data-analyst_default \
//     -v "$PWD/frontend/e2e:/e2e:ro" -v "$PWD/sample_data:/sample_data:ro" -v "$PWD/.e2e-out:/out" \
//     mcr.microsoft.com/playwright:v1.63.0-noble \
//     sh -c "cd /tmp && npm i -s playwright@1.63.0 && node /e2e/smoke.mjs"
//
// It registers a throwaway user, uploads two sample datasets, asks an analysis and a
// prediction question, downloads both Markdown reports, opens the model, predicts, cancels a
// job, and fails on any failed check, uncaught page error, console error or
// Content-Security-Policy violation.

import { readFile } from "node:fs/promises";

import { chromium } from "/tmp/node_modules/playwright/index.mjs";

const BASE = process.env.BASE_URL ?? "http://frontend:8080";
const OUT = process.env.OUT_DIR ?? "/out";
const SAMPLES = process.env.SAMPLE_DATA ?? "/sample_data";
const failures = [];
const problems = [];

function check(label, ok, detail = "") {
  console.log(`  [${ok ? "PASS" : "FAIL"}] ${label}${detail ? ` - ${detail}` : ""}`);
  if (!ok) failures.push(label);
}

/** Visible within the timeout (waits, unlike isVisible, which answers at once). */
async function shows(locator, timeout = 15_000) {
  try {
    await locator.waitFor({ state: "visible", timeout });
    return true;
  } catch {
    return false;
  }
}

// In the container the UI is reached as http://frontend:8080; browsers only honour some
// headers (e.g. Cross-Origin-Opener-Policy) on trustworthy origins (HTTPS or localhost),
// which is how users reach it. Treat this origin the same way.
const browser = await chromium.launch({
  args: [`--unsafely-treat-insecure-origin-as-secure=${BASE}`],
});
const page = await browser.newPage({ viewport: { width: 1360, height: 900 } });
page.on("pageerror", (error) => problems.push(`page error: ${error.message}`));
page.on("console", (message) => {
  if (message.type() === "error") problems.push(`console error: ${message.text()}`);
});
await page.addInitScript(() => {
  document.addEventListener("securitypolicyviolation", (event) => {
    console.error(`CSP violation: ${event.violatedDirective} ${event.blockedURI}`);
  });
});

const nav = (name) => page.getByRole("navigation", { name: "Main" }).getByRole("link", { name });

async function shot(name) {
  await page.screenshot({ path: `${OUT}/${name}.png`, fullPage: true });
}

async function ask(question, jobTypeLabel) {
  await page.getByLabel(jobTypeLabel).check();
  await page.getByLabel("Question", { exact: true }).fill(question);
  await page.getByRole("button", { name: "Run" }).click();
  await page.waitForURL(/\/jobs\/[0-9a-f-]+$/);
}

// Saves the job page's Markdown report next to the screenshots and returns its name and text.
async function downloadReport() {
  const [download] = await Promise.all([
    page.waitForEvent("download"),
    page.getByRole("button", { name: "Download report (.md)" }).click(),
  ]);
  const name = download.suggestedFilename();
  await download.saveAs(`${OUT}/${name}`);
  return { name, text: await readFile(`${OUT}/${name}`, "utf8") };
}

try {
  const email = `ui-smoke-${Date.now()}@example.com`;
  const password = "a-long-ui-smoke-passphrase";

  console.log("1. Register and log in");
  await page.goto(`${BASE}/datasets`);
  check(
    "anonymous visitor lands on the login page",
    await shows(page.getByRole("heading", { name: "Log in", exact: true })),
  );
  await page.getByRole("link", { name: "Create one" }).click();
  await page.getByRole("heading", { name: "Create an account", exact: true }).waitFor();
  await page.getByLabel("Email", { exact: true }).fill(email);
  await page.getByLabel(/^Password/).fill(password);
  await page.getByLabel("Repeat password", { exact: true }).fill(password);
  await page.getByRole("button", { name: "Create account" }).click();
  await page.getByText("Your account was created").waitFor();
  await page.getByRole("heading", { name: "Log in", exact: true }).waitFor();
  await page.getByLabel("Email", { exact: true }).fill(email);
  await page.getByLabel("Password", { exact: true }).fill(password);
  await page.getByRole("button", { name: "Log in" }).click();
  await page.getByRole("heading", { name: "Datasets", exact: true }).waitFor();
  check("logged in", await shows(page.getByText(email)));
  check("token never in the URL", !page.url().includes("ey"));

  console.log("2. Upload sales.csv");
  await page.getByLabel("File", { exact: true }).setInputFiles(`${SAMPLES}/sales.csv`);
  await page.getByRole("button", { name: "Upload" }).click();
  await page.getByRole("heading", { name: "sales", exact: true }).waitFor({ timeout: 60_000 });
  check("profile shown", await page.getByRole("table", { name: "Column profile" }).isVisible());
  await shot("1-dataset");

  console.log("3. Analysis question");
  await ask("total revenue by category", /Analyse/);
  await page.getByRole("heading", { name: /^Summary/ }).waitFor({ timeout: 120_000 });
  check("grounded narrative", await page.getByText("grounded in the computed result").isVisible());
  check(
    "chart rendered from the backend spec",
    (await page.locator(".recharts-surface").count()) > 0,
  );
  check(
    "computed table",
    await page.getByRole("cell", { name: "Electronics" }).first().isVisible(),
  );
  check("status succeeded", await page.getByText("Succeeded").first().isVisible());
  await shot("2-analysis-result");
  const analysisJobId = page.url().split("/jobs/")[1];
  const analysisReport = await downloadReport();
  check(
    "analysis report downloaded as Markdown",
    /^analysis-report-sales-\d{4}-\d{2}-\d{2}\.md$/.test(analysisReport.name),
    analysisReport.name,
  );
  check(
    "report holds the question, the grounded summary and the computed rows",
    analysisReport.text.includes("**Question:** total revenue by category") &&
      analysisReport.text.includes("*Grounded: every number in this summary was checked") &&
      analysisReport.text.includes("| Electronics |") &&
      analysisReport.text.includes("```sql"),
  );
  check("report holds no internal id", !analysisReport.text.includes(analysisJobId));

  console.log("4. Prediction question on churn.csv");
  await nav("Datasets").click();
  await page.getByLabel("File", { exact: true }).setInputFiles(`${SAMPLES}/churn.csv`);
  await page.getByRole("button", { name: "Upload" }).click();
  await page.getByRole("heading", { name: "churn", exact: true }).waitFor({ timeout: 60_000 });
  await ask("predict churn", /Predict/);
  await page.getByRole("heading", { name: "Model", exact: true }).waitFor({ timeout: 240_000 });
  check("model metrics", await page.getByText("Selected model (test)").isVisible());
  check("ML charts rendered", (await page.locator(".recharts-surface, table.heatmap").count()) > 0);
  await shot("3-ml-result");
  const mlReport = await downloadReport();
  check(
    "prediction report downloaded as Markdown",
    /^prediction-report-churn-\d{4}-\d{2}-\d{2}\.md$/.test(mlReport.name),
    mlReport.name,
  );
  check(
    "prediction report holds the model evaluation",
    mlReport.text.includes("**Question:** predict churn") &&
      mlReport.text.includes("| Selected model (test) |"),
  );

  console.log("5. Model page and a prediction");
  await page.getByRole("link", { name: "Open the model" }).click();
  await page.getByRole("heading", { name: "Predict", exact: true }).waitFor();
  await page.getByRole("button", { name: "Predict" }).click();
  await page.getByText(/^Predicted churned/).waitFor({ timeout: 30_000 });
  check("prediction shown", true);
  await shot("4-model");

  console.log("6. Cancel a job");
  await nav("Datasets").click();
  await page.getByRole("link", { name: "churn", exact: true }).click();
  await page.getByRole("heading", { name: "churn", exact: true }).waitFor();
  // Occupy the worker (concurrency 2) with two more jobs through the same API, so the job
  // submitted through the UI below is still queued when it is cancelled.
  const datasetId = page.url().split("/datasets/")[1];
  const session = await page.evaluate(() => sessionStorage.getItem("ada.session"));
  const token = JSON.parse(session ?? "{}").token;
  for (let index = 0; index < 2; index += 1) {
    await page.request.post(`${BASE}/api/v1/datasets/${datasetId}/jobs`, {
      headers: { Authorization: `Bearer ${token}` },
      data: { job_type: "ml", question: "predict churn" },
    });
  }
  await ask("predict churn", /Predict/);
  await page.getByRole("heading", { name: /^Prediction job/ }).waitFor();
  const cancel = page.getByRole("button", { name: "Cancel job" });
  let requested = false;
  if (await cancel.isVisible()) {
    await cancel.click();
    requested = true;
  }
  const cancelledText = page.getByText(/This job was cancelled/);
  const modelHeading = page.getByRole("heading", { name: "Model", exact: true });
  await cancelledText.or(modelHeading).first().waitFor({ timeout: 240_000 });
  const cancelled = await cancelledText.isVisible();
  check(
    "a cancelled job ends cancelled (or had already finished before the request)",
    cancelled || (await modelHeading.isVisible()),
    `${requested ? "cancel requested" : "no cancel button"}; ended ${cancelled ? "cancelled" : "succeeded first"}`,
  );
  await shot("5-cancel");

  console.log("7. Job history");
  await nav("Jobs").click();
  await page.getByRole("heading", { name: "Jobs", exact: true }).waitFor();
  await page.getByRole("link", { name: "churn" }).first().waitFor();
  check("history lists the jobs", (await page.getByRole("row").count()) >= 6);
  await shot("6-jobs");

  console.log("8. Log out");
  await page.getByRole("button", { name: "Log out" }).click();
  await page.getByRole("heading", { name: "Log in", exact: true }).waitFor();
  check("session storage cleared", (await page.evaluate(() => sessionStorage.length)) === 0);
} catch (error) {
  failures.push(`exception: ${error.message}`);
  await shot("error").catch(() => undefined);
} finally {
  await browser.close();
}

check(
  "no page errors, console errors or CSP violations",
  problems.length === 0,
  problems.join(" | "),
);
console.log(
  `\nRESULT: ${failures.length === 0 ? "ALL CHECKS PASSED" : `${failures.length} FAILED: ${failures.join(", ")}`}`,
);
process.exit(failures.length === 0 ? 0 : 1);
