const fs=require('node:fs/promises');
const {pathToFileURL}=require('node:url');
async function main(){
  const [input,output]=process.argv.slice(2);
  const {Workbook,SpreadsheetFile}=await import(pathToFileURL(require.resolve('@oai/artifact-tool')).href);
  const data=JSON.parse(await fs.readFile(input,'utf8'));
  const wb=Workbook.create();
  const summary=wb.worksheets.add('汇总'),detail=wb.worksheets.add('逐题结果');
  const groups=new Map();
  data.rows.forEach(row=>{groups.set(JSON.stringify(row.slice(0,2)),row.slice(0,2));});
  function layout(sheet,last,labels,widths,title,notes){
    sheet.showGridLines=false;
    for(const [i,width] of widths.entries()){
      const col=String.fromCharCode(65+i);
      sheet.getRange(col+':'+col).format.columnWidth=width;
    }
    for(const [row,s] of [[2,title],[3,notes],[4,'原始日志覆盖情况见本次缺件清单。']]){
      sheet.getRange('A'+row+':'+last+row).merge();
      sheet.getRange('A'+row).values=[[s]];
    }
    sheet.getRange('A2:'+last+'2').format.font.bold=true;
    sheet.getRange('A2:'+last+'2').format.rowHeight=30;
    const h=sheet.getRange('A6:'+last+'6');
    h.values=[labels]; h.format.fill='#203957';h.format.font.color='#ffffff';h.format.font.bold=true;
    h.format.rowHeight=25;
    sheet.freezePanes.freezeRows(6);
  }
  layout(summary,'H',['模型','轮次','应评作答项','正确题数','已评分题数','逐题正确率','本轮是否全对','下一步'],[25,15,15,15,15,15,16,22],data.title+' 逐轮评分汇总','本视频共 '+data.questions+' 道题，每轮 '+data.instances+' 个作答实例，正确率按已判实例计算。');
  layout(detail,'H',['模型','轮次','作答实例','判定','得分','证据评价','判分理由','模型原回答'],[25,15,21,15,9,20,95,85],data.title+' 逐题评分','1 为正确，0 为错误；缺测或未判留空。');
  const end=6+data.rows.length;
  detail.getRange('A7:H'+end).values=data.rows;
  detail.getRange('G7:H'+end).format.wrapText=true;
  data.rows.forEach((r,i)=>{
    detail.getRange('A'+(7+i)+':H'+(7+i)).format.rowHeight=Math.max(24,18*Math.ceil(String(r[6]||'').length/85)+5);
  });
  let i=7;
  for(const group of groups.values()){
    const rg=(c)=>"'逐题结果'!$"+c+"$7:$"+c+"$"+end;
    const criteria=rg('A')+',A'+i+','+rg('B')+',B'+i;
    summary.getRange('A'+i+':C'+i).values=[[...group,data.instances]];
    summary.getRange('D'+i+':H'+i).formulas=[[
      '=SUMIFS('+rg('E')+','+criteria+')',
      '=COUNTIFS('+criteria+','+rg('D')+',"正确")+COUNTIFS('+criteria+','+rg('D')+',"错误")',
      '=IF(E'+i+'=0,"",D'+i+'/E'+i+')',
      '=IF(E'+i+'<>C'+i+',"待评完",IF(D'+i+'=C'+i+',"是","否"))',
      '=IF(E'+i+'<>C'+i+',"补齐评分","已评完")'
    ]];
    summary.getRange('F'+i).setNumberFormat('0.0%');i++;
  }
  const exported=await SpreadsheetFile.exportXlsx(wb);
  await exported.save(output);
}
main().catch(e=>{console.error(e);process.exitCode=1;});
