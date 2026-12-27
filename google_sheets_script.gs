/**
 * Google Apps Script Web App for Solvr Tech WhatsApp Lead Bot.
 *
 * Setup:
 * 1. Open your Google Sheet (or create a new blank one).
 * 2. Click Extensions -> Apps Script.
 * 3. Replace Code.gs with this entire file.
 * 4. Optional: Set SHARED_SECRET below to match GOOGLE_SHEETS_SECRET in your .env.
 * 5. Click Deploy -> New deployment -> Web app:
 *    - Execute as: Me
 *    - Who has access: Anyone
 * 6. Copy the generated Web App URL into GOOGLE_SHEETS_WEBHOOK_URL in your .env.
 */

const SPREADSHEET_ID = ""; // Optional: set if running as a standalone Apps Script project
const SHEET_NAME = "Leads";
const SHARED_SECRET = ""; // Optional: match GOOGLE_SHEETS_SECRET in .env

const HEADERS = [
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
    const rowRange = sheet.getRange(newRow, 1, 1, HEADERS.length);
    rowRange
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
