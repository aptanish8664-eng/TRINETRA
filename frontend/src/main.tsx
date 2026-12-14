import React from 'react'
import ReactDOM from 'react-dom/client'
import App from './App'
import './styles.css'
import './forms.css'   // shared form field styles; last so they apply on every page
import './theme.css'   // shared checkboxes, radios, selects and kicker type, from the design tokens
import './access-theme.css'   // sign-in, register and General console: readable type and solid panels over the video

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode><App /></React.StrictMode>,
)
