import { BPS_LIST, ROLE_LIST } from "@/lib/lists"

/** Roles an employee can have; IT Super Admin is given on the Users page only. */
export const staffRoleOptions = () => ROLE_LIST.filter((r) => r.value !== "IT_SUPERADMIN")

export const STAFF_DEPARTMENT_OPTIONS = [
  { value: "HR", label: "Human Resources" },
  { value: "FINANCE", label: "Finance" },
  { value: "OPERATIONS", label: "Operations" },
  { value: "IT", label: "Information Technology" },
  { value: "SECURITY", label: "Security" },
  { value: "ADMIN", label: "Administration" },
  { value: "LEGAL", label: "Legal" },
  { value: "PROCUREMENT", label: "Procurement" },
  { value: "ENFORCEMENT", label: "Enforcement" },
  { value: "APPRAISEMENT", label: "Appraisement" },
  { value: "CUSTOMS", label: "Customs" },
]

export const STAFF_EMPLOYMENT_TYPE_OPTIONS = [
  { value: "full-time", label: "Full Time" },
  { value: "part-time", label: "Part Time" },
  { value: "contract", label: "Contract" },
  { value: "intern", label: "Intern" },
  { value: "probation", label: "Probation" },
]

/** Managed in System Configuration → Lists & Options. */
export const STAFF_BPS_OPTIONS = BPS_LIST

export const STAFF_QUALIFICATION_OPTIONS = [
  { value: "matric", label: "Matric" },
  { value: "intermediate", label: "Intermediate" },
  { value: "bachelors", label: "Bachelor's Degree" },
  { value: "masters", label: "Master's Degree" },
  { value: "mphil", label: "M.Phil" },
  { value: "phd", label: "PhD" },
  { value: "others", label: "Others" },
]
