/** @type {import('tailwindcss').Config} */
export default {
  darkMode: ["class"],
  content: [
    "./index.html",
    "./src/**/*.{js,ts,jsx,tsx}",
  ],
  theme: {
    extend: {
      colors: {
        border: "hsl(var(--border, 0 0% 20%))",
        input: "hsl(var(--input, 0 0% 20%))",
        ring: "hsl(var(--ring, 0 0% 80%))",
        background: "hsl(var(--background, 0 0% 5%))",
        foreground: "hsl(var(--foreground, 0 0% 95%))",
        primary: {
          DEFAULT: "hsl(var(--primary, 0 0% 98%))",
          foreground: "hsl(var(--primary-foreground, 0 0% 9%))",
        },
        secondary: {
          DEFAULT: "hsl(var(--secondary, 0 0% 15%))",
          foreground: "hsl(var(--secondary-foreground, 0 0% 98%))",
        },
        muted: {
          DEFAULT: "hsl(var(--muted, 0 0% 15%))",
          foreground: "hsl(var(--muted-foreground, 0 0% 60%))",
        },
        accent: {
          DEFAULT: "hsl(var(--accent, 0 0% 15%))",
          foreground: "hsl(var(--accent-foreground, 0 0% 98%))",
        },
        card: {
          DEFAULT: "hsl(var(--card, 0 0% 8%))",
          foreground: "hsl(var(--card-foreground, 0 0% 98%))",
        },
      },
      borderRadius: {
        lg: "var(--radius, 0.5rem)",
        md: "calc(var(--radius, 0.5rem) - 2px)",
        sm: "calc(var(--radius, 0.5rem) - 4px)",
      },
      fontFamily: {
        sans: ["Manrope", "Inter", "system-ui", "sans-serif"],
        mono: ["JetBrains Mono", "ui-monospace", "monospace"],
      },
    },
  },
  plugins: [],
}
