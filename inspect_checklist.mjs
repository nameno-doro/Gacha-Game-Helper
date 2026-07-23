import { FileBlob, SpreadsheetFile } from "@oai/artifact-tool";

const input = await FileBlob.load("C:/Users/10973/Desktop/黑盒测试清单.xlsx");
const wb = await SpreadsheetFile.importXlsx(input);
const summary = await wb.inspect({
  kind: "workbook,sheet,table,region",
  maxChars: 20000,
  tableMaxRows: 200,
  tableMaxCols: 30,
  tableMaxCellChars: 300,
});
console.log(summary.ndjson);

const sheets = wb.worksheets.items;
for (const sheet of sheets) {
  const used = sheet.getUsedRange();
  console.log(`SHEET:${sheet.name}`);
  console.log(JSON.stringify({ values: used?.values ?? null, formulas: used?.formulas ?? null }));
}
