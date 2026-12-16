import {chromium} from 'playwright-core';
import fs from 'node:fs';
import path from 'node:path';
import {baseDir} from '../tools/files.mjs';
export const artifacts = path.join(baseDir,'artifacts');
export async function browser() {
  const exe=[process.env.CHROME_PATH,'/usr/bin/google-chrome','/usr/bin/chromium','/Applications/Google Chrome.app/Contents/MacOS/Google Chrome','C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe','C:/Program Files/Google/Chrome/Application/chrome.exe'].find(s=>s&&fs.existsSync(s));
  return chromium.launch({headless:true,executablePath:exe});
}
export async function pageFor(b,html,options={}) {
  const p=await b.newPage({viewport:{width:784,height:740},reducedMotion:'reduce',locale:'zh-CN',...options});
  p.setDefaultTimeout(4000);
  p.failures=[];
  p.on('pageerror',err=>p.failures.push(String(err)));
  await p.route('**/*',r=>r.request().url()==='http://fixture.test/'?r.fulfill({status:200,contentType:'text/html;charset=utf-8',body:html}):r.abort());
  await p.goto('http://fixture.test/');
  return p;
}
export async function shot(p,name) {
  fs.mkdirSync(artifacts,{recursive:true});
  await p.screenshot({path:path.join(artifacts,name+'.png'),animations:'disabled'});
}
