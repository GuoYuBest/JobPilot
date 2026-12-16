import { createRoot } from 'react-dom/client'
import '@xyflow/react/dist/style.css'
import './monitor.css'
import './flow.css'
import './responsive.css'
import { Monitor } from './Monitor'

createRoot(document.getElementById('root')!).render(<Monitor />)
