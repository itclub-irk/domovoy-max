import type { Config } from "tailwindcss";

/**
 * Design tokens — точно отражают палитру из dictionary.html прототипа.
 * Все остальные страницы должны строиться поверх этих токенов, чтобы
 * сохранять цельность системы.
 */
export default {
  content: ["./index.html", "./src/**/*.{ts,tsx}"],
  theme: {
    extend: {
      colors: {
        bg:       "#efeae0",
        paper:    "#e8e3d6",
        surface:  "#f3eee4",
        surface2: "#e3ddcf",
        line: {
          DEFAULT: "#cfc8b6",
          soft:    "#d9d2c1",
          strong:  "#aea691",
        },
        ink: {
          1: "#2a2620",
          2: "#4a4439",
          3: "#797261",
          4: "#9c9583",
        },
        accent: {
          DEFAULT: "#3e6042",
          2:       "#2f4f33",
          soft:    "#d5ddc8",
        },
        danger: {
          DEFAULT: "#8a4338",
          soft:    "#e8d4cf",
        },
        warning: { DEFAULT: "#856726" },
        censor:  "#4a443a",
      },
      fontFamily: {
        sans: ['"IBM Plex Sans"', "sans-serif"],
        mono: ['"IBM Plex Mono"', "monospace"],
      },
      fontSize: {
        "10": ["10px", { lineHeight: "1.4" }],
        "11": ["11px", { lineHeight: "1.4" }],
        "11.5":["11.5px",{ lineHeight: "1.45" }],
        "12":  ["12px", { lineHeight: "1.45" }],
        "12.5":["12.5px",{ lineHeight: "1.5" }],
        "13":  ["13px", { lineHeight: "1.5" }],
        "13.5":["13.5px",{ lineHeight: "1.55" }],
        "14":  ["14px", { lineHeight: "1.55" }],
        "14.5":["14.5px",{ lineHeight: "1.6" }],
        "16":  ["16px", { lineHeight: "1.5" }],
        "18":  ["18px", { lineHeight: "1.3" }],
        "22":  ["22px", { lineHeight: "1.2" }],
        "44":  ["44px", { lineHeight: "1.05", letterSpacing: "-0.025em" }],
      },
    },
  },
  plugins: [],
} satisfies Config;
