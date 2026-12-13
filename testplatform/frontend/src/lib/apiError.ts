// The message of a failed API call: the JSON error body's `detail` string (a refusal's own message,
// printed verbatim by the pages), else status + body text.
export async function errorText(r: Response): Promise<string> {
  const text = await r.text();
  try {
    const detail = JSON.parse(text)?.detail;
    if (typeof detail === 'string' && detail) return detail;
    if (detail) return JSON.stringify(detail);
  } catch { /* not JSON */ }
  return `${r.status} ${text}`;
}
