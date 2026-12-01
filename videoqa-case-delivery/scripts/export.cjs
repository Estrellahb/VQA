const fs = require('node:fs/promises');
const path = require('node:path');
const {pathToFileURL} = require('node:url');
const {chromium} = require('playwright');

async function main() {
  const [video, questions, output] = process.argv.slice(2);
  if (!output) throw Error('Usage: node export.cjs video.mp4 questions.json output.zip');
  const data = JSON.parse(await fs.readFile(questions, 'utf8'));
  const channel = process.env.VIDEOQA_BROWSER || (process.platform === 'win32' ? 'msedge' : 'chrome');
  const browser = await chromium.launch({channel, headless:true});
  try {
    const context = await browser.newContext({acceptDownloads:true, offline:true});
    const page = await context.newPage();
    const html = path.resolve(__dirname, '../assets/videoqa-v1.1.1.html');
    await page.goto(pathToFileURL(html).href);
    await page.locator('#videoFile').setInputFiles(path.resolve(video));
    await page.waitForFunction(() => playable(), null, {timeout:30000});
    await page.evaluate(input => {
      const {duration_sec, ...fields} = input;
      Object.assign(model, fields);
      renderVideoMetadata();
      refresh();
      forExport(); // surface the tool's own validation error before waiting for a download
    }, data);
    const transfer = page.waitForEvent('download', {timeout:180000});
    await page.locator('#zipBtn').click();
    const download = await transfer;
    await fs.mkdir(path.dirname(path.resolve(output)), {recursive:true});
    const temp = await fs.mkdtemp(path.join(path.dirname(path.resolve(output)), '.export-'));
    try {
      const staged = path.join(temp, 'delivery.zip');
      await download.saveAs(staged);
      await fs.copyFile(staged, output, require('node:fs').constants.COPYFILE_EXCL);
    } finally {await fs.rm(temp, {recursive:true,force:true});}
    console.log(await page.locator('#status').innerText());
  } finally { await browser.close(); }
}
main().catch(err => {console.error(err.message);process.exitCode=1;});
