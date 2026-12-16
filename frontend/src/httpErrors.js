// FastAPI's HTTPException sends {detail: "text"}; request validation (422) sends
// {detail: [{msg, ...}]}. new Error(list) showed "[object Object]" on screen.
export function detailText(detail) {
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) {
    const msgs = detail.map((d) => (d && typeof d.msg === 'string' ? d.msg : null)).filter(Boolean);
    return msgs.length ? msgs.join('; ') : null;
  }
  return null;
}
