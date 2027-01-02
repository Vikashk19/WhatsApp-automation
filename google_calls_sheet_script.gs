/**
 * Google Apps Script Web App for Solvr Tech — AI Voice Call Leads Sheet.
 *
 * Setup:
 * 1. Open "Solvr Tech - AI Voice Call Leads" sheet:
 *    https://docs.google.com/spreadsheets/d/13e2LpMSlCtPNXYeWduD9jiH-Wr1SJsbEf_FdmHppnkM/edit
 * 2. Go to Extensions -> Apps Script.
 * 3. Replace Code.gs with this entire file and press Ctrl+S.
 * 4. Optional: Set SHARED_SECRET below to match CALLS_SHEETS_SECRET on Render.
 * 5. Click Deploy -> New deployment -> Web app:
 *    - Execute as: Me
 *    - Who has access: Anyone
 * 6. Copy the generated /exec URL into CALLS_SHEETS_WEBHOOK_URL on Render (Environment tab).
 */

const SPREADSHEET_ID = "13e2LpMSlCtPNXYeWduD9jiH-Wr1SJsbEf_FdmHppnkM";
const SHEET_NAME = "Calls";
const SHARED_SECRET = ""; // Optional: match CALLS_SHEETS_SECRET in .env / Render

const HEADERS = [
  "Timestamp (UTC)",
  "Call ID",
  "Channel",
  "Caller Phone",
  "Client Name",
  "Business Name",
  "Business Type",
  "Location",
  "Email / Callback",
  "Project Type",
  "Required Features",
  "Timeline",
  "Executive Summary",
  "Additional Notes",
  "Call Transcript",
];

function doPost(e) {
  try {
    const data = JSON.parse(e.postData.contents || "{}");

    if (SHARED_SECRET && data.secret !== SHARED_SECRET) {
      return jsonResponse({ ok: false, error: "unauthorized" });
    }

    const ss = SPREADSHEET_ID
      ? SpreadsheetApp.openById(SPREADSHEET_ID)
      : SpreadsheetApp.getActiveSpreadsheet();
    let sheet = ss.getSheetByName(SHEET_NAME);
    if (!sheet) {
      sheet = ss.insertSheet(SHEET_NAME);
    }

    if (sheet.getLastRow() === 0) {
      sheet.appendRow(HEADERS);
      sheet.getRange(1, 1, 1, HEADERS.length).setFontWeight("bold");
      sheet.setFrozenRows(1);
    }

    sheet.appendRow([
      data.timestamp_utc || new Date().toISOString(),
      data.call_id || "",
      data.channel || "AI Voice Call",
      data.caller_phone || "",
      data.client_name || "",
      data.business_name || "",
      data.business_type || "",
      data.location || "",
      data.contact_email || "",
      data.project_type || "",
      data.required_features || "",
      data.timeline || "",
      data.executive_summary || "",
      data.additional_notes || "",
      data.call_transcript || "",
    ]);

    const newRow = sheet.getLastRow();
    sheet
      .getRange(newRow, 1, 1, HEADERS.length)
      .setFontFamily("Arial")
      .setFontSize(11)
      .setVerticalAlignment("top")
      .setWrap(true);
    sheet.setRowHeight(newRow, 120);

    return jsonResponse({ ok: true, row: newRow });
  } catch (err) {
    return jsonResponse({ ok: false, error: String(err) });
  }
}

function jsonResponse(obj) {
  return ContentService
    .createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}
