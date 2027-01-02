/**
 * Unified Google Apps Script Web App for Solvr Tech (One Workbook, Two Tabs).
 *
 * Workbook: "Solvr Tech - WhatsApp Leads"
 *   - Tab "Leads" (20 cols, A–T): WhatsApp chatbot leads
 *   - Tab "Calls" (15 cols, A–O): AI Voice Calling Agent leads
 *
 * How it routes:
 *   - If the JSON payload contains `call_id` or `call_transcript` -> appends to "Calls"
 *   - Otherwise -> appends to "Leads"
 *
 * Setup:
 * 1. Open your Google Sheet -> Extensions -> Apps Script.
 * 2. Replace Code.gs with this entire file and press Ctrl+S.
 * 3. Optional: Set SHARED_SECRET below to match GOOGLE_SHEETS_SECRET / CALLS_SHEETS_SECRET.
 * 4. Click Deploy -> Manage deployments -> Edit (pencil) -> Version: New version
 *    (Execute as: Me, Who has access: Anyone) -> Deploy.
 * 5. Both GOOGLE_SHEETS_WEBHOOK_URL and CALLS_SHEETS_WEBHOOK_URL can safely use this same /exec URL.
 */

const SPREADSHEET_ID = "1lvz_Rwzau7veUfApiEZEen37NNa3Q-P92LcdiEfhB_s"; // Solvr Tech - WhatsApp Leads
const LEADS_SHEET_NAME = "Leads";
const CALLS_SHEET_NAME = "Calls";
const SHARED_SECRET = ""; // Optional: match GOOGLE_SHEETS_SECRET / CALLS_SHEETS_SECRET in .env / Render

const LEADS_HEADERS = [
  "Timestamp (UTC)",
  "Lead ID",
  "WhatsApp Number",
  "WhatsApp Name",
  "Client Name",
  "Business Name",
  "Business Type",
  "Location",
  "Email / Callback",
  "Website Goal",
  "Pages Needed",
  "Required Features",
  "Existing Assets",
  "Design Preferences",
  "Budget Range",
  "Timeline",
  "Executive Summary",
  "Additional Notes",
  "Conversation Transcript",
  "Voice Note / Client Note",
];

const CALLS_HEADERS = [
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

function getOrInitSheet(ss, sheetName, headers) {
  let sheet = ss.getSheetByName(sheetName);
  if (!sheet) {
    sheet = ss.insertSheet(sheetName);
  }
  if (sheet.getLastRow() === 0) {
    sheet.appendRow(headers);
    const hdr = sheet.getRange(1, 1, 1, headers.length);
    hdr
      .setBackground("#0F172A")
      .setFontColor("#FFFFFF")
      .setFontFamily("Arial")
      .setFontSize(11)
      .setFontWeight("bold")
      .setHorizontalAlignment("center")
      .setVerticalAlignment("middle")
      .setWrap(true);
    sheet.setRowHeight(1, 50);
    sheet.setFrozenRows(1);
    sheet.setFrozenColumns(2);
  }
  return sheet;
}

function styleNewRow(sheet, rowIndex, colCount, tintedCols) {
  const rowRange = sheet.getRange(rowIndex, 1, 1, colCount);
  rowRange
    .setFontFamily("Arial")
    .setFontSize(11)
    .setFontColor("#172133")
    .setHorizontalAlignment("left")
    .setVerticalAlignment("top")
    .setWrap(true)
    .setBorder(true, true, true, true, true, true, "#CBD5E1", SpreadsheetApp.BorderStyle.SOLID);

  sheet
    .getRange(rowIndex, 2)
    .setHorizontalAlignment("center")
    .setVerticalAlignment("middle")
    .setFontWeight("bold");

  if (tintedCols) {
    Object.keys(tintedCols).forEach((colNum) => {
      sheet.getRange(rowIndex, Number(colNum)).setBackground(tintedCols[colNum]);
    });
  }

  sheet.setRowHeight(rowIndex, 120);
}

function doPost(e) {
  try {
    const data = JSON.parse(e.postData.contents || "{}");

    if (SHARED_SECRET && data.secret !== SHARED_SECRET) {
      return jsonResponse({ ok: false, error: "unauthorized" });
    }

    const ss = SPREADSHEET_ID
      ? SpreadsheetApp.openById(SPREADSHEET_ID)
      : SpreadsheetApp.getActiveSpreadsheet();

    const isCall = Boolean(data.call_id || data.call_transcript || data.sheet === CALLS_SHEET_NAME);

    if (isCall) {
      const sheet = getOrInitSheet(ss, CALLS_SHEET_NAME, CALLS_HEADERS);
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
      styleNewRow(sheet, newRow, CALLS_HEADERS.length, {
        13: "#EFF6FF", // M: Executive Summary
        15: "#F5F3FF", // O: Call Transcript
      });
      return jsonResponse({ ok: true, sheet: CALLS_SHEET_NAME, row: newRow });
    }

    const sheet = getOrInitSheet(ss, LEADS_SHEET_NAME, LEADS_HEADERS);
    sheet.appendRow([
      data.timestamp_utc || new Date().toISOString(),
      data.lead_id || "",
      data.whatsapp_number || "",
      data.whatsapp_name || "",
      data.client_name || "",
      data.business_name || "",
      data.business_type || "",
      data.location || "",
      data.contact_email || "",
      data.website_goal || "",
      data.pages_needed || "",
      data.required_features || "",
      data.existing_assets || "",
      data.design_preferences || "",
      data.budget_range || "",
      data.timeline || "",
      data.executive_summary || "",
      data.additional_notes || "",
      data.conversation_transcript || "",
      data.voice_note || "",
    ]);
    const newRow = sheet.getLastRow();
    styleNewRow(sheet, newRow, LEADS_HEADERS.length, {
      20: "#EFF6FF", // T: Voice Note / Client Note
    });
    return jsonResponse({ ok: true, sheet: LEADS_SHEET_NAME, row: newRow });
  } catch (err) {
    return jsonResponse({ ok: false, error: String(err) });
  }
}

function jsonResponse(obj) {
  return ContentService
    .createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}
