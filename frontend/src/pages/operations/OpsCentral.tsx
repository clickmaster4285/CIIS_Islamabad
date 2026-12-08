import { Navigate } from "react-router-dom"
import { ROUTES } from "@/routes/config"

/** The Central Ops page was retired: fetching connected cameras now lives on ML Servers. */
export default function OpsCentralPage() {
  return <Navigate to={ROUTES.OPS_ML_SERVERS} replace />
}
