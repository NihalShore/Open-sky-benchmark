import { chromium } from "playwright";

const browser = await chromium.launch({ headless: true });
const page = await browser.newPage();
const errors = [];
page.on("pageerror", error => errors.push(error.message));
try {
  const response = await page.goto("http://127.0.0.1:4173/", { waitUntil: "networkidle" });
  if (!response || response.status() !== 200) throw new Error("Viewer page did not return HTTP 200");
  await page.getByRole("heading", { name: /find a field/i }).waitFor();
  await page.getByRole("group", { name: /comparison mode/i }).waitFor();
  for (const mode of ["Swipe", "Side by side", "Difference"]) {
    await page.getByRole("button", { name: new RegExp(mode, "i") }).click();
  }
  await page.locator(".mode-button[data-mode=blink]").click();
  if (errors.length) throw new Error("Browser errors: " + errors.join("; "));
  console.log("Browser smoke checks passed: page loads, viewer controls exist, mode switching works.");
} finally {
  await browser.close();
}
