import React from 'react'
import ReactDOM from 'react-dom/client'
import App from './App.jsx'
// The UI font ships with the app (no request to Google Fonts: works offline and on a LAN-only install).
import '@fontsource-variable/quicksand'
import './index.css'
import { applyTheme, followSystemTheme } from './utils/theme'

applyTheme()
followSystemTheme()

ReactDOM.createRoot(document.getElementById('root')).render(
    <React.StrictMode>
        <App />
    </React.StrictMode>,
)
