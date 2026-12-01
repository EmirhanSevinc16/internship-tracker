---
name: sloth-listing-ui
description: Design system and UI specification for the Internship Tracker Decision Support Interface inspired by slothUI Listing Cards.
---

# slothUI Listing Card Design System

## 1. Typography
- **Primary UI Font:** `'Plus Jakarta Sans', -apple-system, BlinkMacSystemFont, sans-serif` (loaded via Google Fonts).
- **Numeric & Score Font:** `'JetBrains Mono', monospace` with `font-variant-numeric: tabular-nums;` for all scores, counts, and metrics.

## 2. Color Palette
- **Page Background:** `#F4F5F7` (soft cool light gray)
- **Card & Filter Bar Surface:** `#FFFFFF`
- **Border:** `1px solid #E5E7EB`
- **Card Shadow:** `0 2px 10px rgba(17, 24, 39, 0.04)`
- **Primary Text:** `#111827`
- **Secondary Text:** `#6B7280`
- **Primary Action (Indigo):** `#4F46E5` (Hover: `#4338CA`, Text: `#FFFFFF`)
- **Positive Pill Badge:** Background `#ECFDF5`, Text `#065F46`, Border `#A7F3D0`
- **Negative Pill Badge:** Background `#FEF2F2`, Text `#991B1B`, Border `#FECACA`
- **Neutral / Platform Badge:** Background `#F3F4F6`, Text `#374151`, Border `#E5E7EB`

## 3. Radii & Spacing
- **Listing Cards:** `border-radius: 16px`, generous internal padding (`20px 24px`), `14px` vertical gap between cards.
- **Filter Pills & Primary/Secondary Action Buttons:** `border-radius: 9999px` (pill) or `10px` (compact action controls).
- **Monogram Avatar Block:** `48px x 48px`, `border-radius: 12px`, soft tinted background (`#EEF2FF`), indigo text (`#4338CA`), bold 2–3 uppercase initials.

## 4. Anti-AI-Slop Rule
- **No decorative emoji clutter** in headings, filter labels, badges, or buttons.
- Use **only clean typographic symbols**: `★`, `↗`, `✓`, `✕`, `•`.

## 5. Responsive & Mobile Ergonomics
- Below `768px`, card columns stack vertically in clean reading order (Monogram/Header → Score & Badges → Action Buttons).
- All interactive buttons and filter pills must maintain `min-height: 44px` for comfortable single-thumb mobile tapping.
