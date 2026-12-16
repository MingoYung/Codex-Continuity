import {test} from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import {selectBundle} from '../tools/configure.mjs';
test('choose only a unique or explicit UI file from the installed version',()=>{
  const dir=fs.mkdtempSync(path.join(os.tmpdir(),'continuity-ui-'));
  const files=['explorer-v0.6.27-right-10px.js','explorer-v0.6.27-left.js','explorer-v0.6.26-left.js'];
  try{
    const select=arg=>selectBundle(dir,'0.6.27',arg);
    assert.throws(()=>select());
    for(const name of files.slice(1))fs.writeFileSync(path.join(dir,name),'');
    assert.equal(select(),files[1]);
    fs.writeFileSync(path.join(dir,files[0]),'');
    assert.throws(()=>select());
    assert.throws(()=>select('../'+files[0]));
    assert.throws(()=>select(files[2]));
    assert.equal(select(files[0]),files[0]);
  }finally{
    for(const name of files) if(fs.existsSync(path.join(dir,name)))fs.unlinkSync(path.join(dir,name));
    fs.rmdirSync(dir);
  }
});
