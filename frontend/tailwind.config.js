/** @type {import('tailwindcss').Config} */
export default {
    // The `dark` class on <html> (src/utils/theme.js): the system setting, or the theme chosen in the command palette.
    darkMode: 'class',
    content: [
        "./index.html",
        "./src/**/*.{js,ts,jsx,tsx}",
    ],
    theme: {
        extend: {
            fontFamily: {
                sans: ['"Quicksand Variable"', 'Quicksand', 'system-ui', 'sans-serif'],
            },
            colors: {
                gray: {
                    150: '#ECEEF1',
                    250: '#D6DAE0',
                    450: '#828B98',
                    650: '#46505E',
                    750: '#374151',
                    850: '#18212F',
                    950: '#0B1120',
                },
                rose: {
                    450: '#F43F5E',
                },
                muted: 'rgb(var(--text-muted) / <alpha-value>)',
                subtle: 'rgb(var(--text-subtle) / <alpha-value>)',
                'icon-muted': 'rgb(var(--icon-muted) / <alpha-value>)',
                'badge-danger': 'rgb(var(--badge-danger-bg) / <alpha-value>)',
                'badge-warning': 'rgb(var(--badge-warning-bg) / <alpha-value>)',
                'badge-selected': 'rgb(var(--badge-selected-bg) / <alpha-value>)',
                'status-pass': 'rgb(var(--status-pass) / <alpha-value>)',
                'status-fail': 'rgb(var(--status-fail) / <alpha-value>)',
            }
        },
    },
    plugins: [],
}
