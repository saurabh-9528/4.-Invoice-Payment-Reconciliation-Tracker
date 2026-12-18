import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "Invoice & Payment Reconciliation Tracker",
  description: "INR receivables billing and bank reconciliation workspace",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
