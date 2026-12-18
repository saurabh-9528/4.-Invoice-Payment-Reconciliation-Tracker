export function formatInr(minor: number): string {
  const neg = minor < 0;
  const abs = Math.abs(minor);
  const rupees = Math.floor(abs / 100);
  const paise = abs % 100;
  const formattedRupees = rupees.toLocaleString("en-IN");
  return `${neg ? "-" : ""}₹${formattedRupees}.${String(paise).padStart(2, "0")}`;
}

export function formatQty(milli: number): string {
  const val = milli / 1000;
  return Number.isInteger(val) ? String(val) : val.toFixed(3).replace(/\.?0+$/, "");
}

export function formatDate(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso + (iso.length === 10 ? "T00:00:00" : ""));
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleDateString("en-IN", {
    day: "2-digit",
    month: "short",
    year: "numeric",
  });
}
