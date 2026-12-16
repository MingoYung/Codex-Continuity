import path from 'node:path';
import {pathToFileURL} from 'node:url';
import {dist,output} from './files.mjs';
import {compose} from './build.mjs';
import {pageMarkup,installFixture,fakeExplorer} from '../tests/fixture.mjs';

export function demoData() {
  const content=[
    ['导入与校验',5,['确认样本格式','核对列名','跳过空行','检查缺失值','报告重复项','确认字段映射','审核示例数据','确认导入规则','测试编码检测','撤回一次导入','复核错误提示','归档测试报告']],
    ['搜索与筛选',2,['标题搜索','日期筛选','清除筛选','排序稳定性','组合搜索','保留浏览位置','键盘导航','空结果提示']],
    ['性能观察',2,['记录冷启动时间','确认采样范围','采集首屏时间','收集滚动帧率','检查内存变化','比较前后数据','汇总性能记录']],
    ['无障碍检查',2,['检查语义结构','核对朗读顺序','验收对比度','复测键盘焦点','检查字号缩放']],
    ['导出与备份',3,['导出小样本','核对行数','校验字符编码','测试长文件名','批量导出','冲突提示','检查备份','恢复演练','比对恢复结果']],
    ['正式发布',2,['更新说明','标注已知限制','打包','全新环境试用','发布验收']]
  ];
  return {schema:1,thread:'fixture-id',mtime:0,groups:content.map(([title,done,items],g)=>({title,items:items.map((title,i)=>{
    const state=i<done?'done':g===0&&i<8?'me':g===2&&i<4?'sampling':i<[9,3,6,3,8,4][g]?'active':'blocked';
    const note={done:'已核对结果并记录验收凭据。',me:'请项目负责人确认后再继续。',active:'正在核对实际结果，验收通过后计入完成数。',sampling:'继续采集样本，结束后统一计算。',blocked:'等待前置任务通过验收。'}[state];
    return {title,state,note};
  })}))};
}
export function demoHTML() {
  const data=demoData();
  const setup='('+installFixture.toString()+')('+JSON.stringify(JSON.stringify(data))+',"fixture-id");';
  const script=compose(fakeExplorer(),[{thread:'fixture-id',contains:'资料库',file:'fixture.json'}]);
  const controls='document.querySelector(".heading").dispatchEvent(new MouseEvent("click",{bubbles:true,detail:1}));document.querySelector(".controls").addEventListener("click",e=>{const a=e.target.closest("button"); if(a)document.querySelector(".preview span").textContent="预览模式 · "+a.getAttribute("aria-label")+"不会操作真实任务";});';
  return pageMarkup().replace('</body>','<script>'+[setup,script,controls].join('\n').replace(/<\/script/gi,'<\\/script')+'</script></body>');
}
if (process.argv[1] && import.meta.url===pathToFileURL(process.argv[1]).href) {
  const dest=path.join(dist,'目标栏交互预览.html');
  output(dest,demoHTML());console.log(dest);
}
