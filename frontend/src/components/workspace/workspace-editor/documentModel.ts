export function normalizeEditorPastedText(text: string): string {
  return text.replace(/\s*\r?\n+\s*/g, " ").trim();
}
