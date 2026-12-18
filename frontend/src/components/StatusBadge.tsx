import React from "react";

type Variant = "success" | "warning" | "error" | "neutral" | "teal";

const STYLES: Record<Variant, string> = {
  success: "bg-[#DCFCE7] text-[#166534]",
  warning: "bg-[#FEF3C7] text-[#854D0E]",
  error: "bg-[#FEE2E2] text-[#A3182D]",
  neutral: "bg-[#F1F5F9] text-[#53647A]",
  teal: "bg-[#E6F4F2] text-[#006B61]",
};

export function StatusBadge({
  variant,
  label,
}: {
  variant: Variant;
  label: string;
}) {
  return (
    <span
      className={`inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 text-xs font-semibold whitespace-nowrap ${STYLES[variant]}`}
    >
      {variant === "success" || variant === "teal" ? (
        <svg width="12" height="12" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">
          <path d="M13.78 4.22a.75.75 0 0 1 0 1.06l-7.25 7.25a.75.75 0 0 1-1.06 0L2.22 9.28a.75.75 0 0 1 1.06-1.06L6 10.94l6.72-6.72a.75.75 0 0 1 1.06 0Z" />
        </svg>
      ) : variant === "warning" ? (
        <svg width="12" height="12" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">
          <path d="M8 1.5a6.5 6.5 0 1 0 0 13 6.5 6.5 0 0 0 0-13ZM8 4a.75.75 0 0 1 .75.75v2.94l1.97 1.18a.75.75 0 1 1-.77 1.29l-2.33-1.4A.75.75 0 0 1 7.25 8V4.75A.75.75 0 0 1 8 4Z" />
        </svg>
      ) : variant === "error" ? (
        <svg width="12" height="12" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">
          <path d="M8.982 1.566a1.13 1.13 0 0 0-1.96 0L.165 13.233c-.457.778.091 1.767.98 1.767h13.713c.889 0 1.438-.99.98-1.767L8.982 1.566ZM8 5a.75.75 0 0 1 .75.75v3.5a.75.75 0 0 1-1.5 0v-3.5A.75.75 0 0 1 8 5Zm0 7.5a.875.875 0 1 1 0-1.75.875.875 0 0 1 0 1.75Z" />
        </svg>
      ) : (
        <svg width="10" height="10" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">
          <circle cx="8" cy="8" r="4" />
        </svg>
      )}
      {label}
    </span>
  );
}
