import { useState, useEffect, lazy, Suspense } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { SourceLocationSelect } from "@/components/sync/source-location-select"
import { ALL_SOURCE_LOCATIONS, useSourceLocations } from "@/lib/source-location"
import { WalkInStepIndicator } from "@/components/walk-in/step-indicator"
import { Button } from "@/components/ui/button"
import { Avatar, AvatarFallback, AvatarImage } from "@/components/ui/avatar"
import { useToast } from "@/hooks/use-toast"
import { createVisitor, fetchVisitors, getVisitor, deleteVisitor, getErrorToastMessage, getVisitorCreatedBy, saveDraftToStore, updateVisitor, type VisitorRecord } from "@/lib/visitor-api"
import { enrollVisitorPhotosBestEffort } from "@/lib/visitor-face-api"
import { getVisitorPhotoUrl } from "@/lib/image-match"
import { buildVisitorQrPayload, validateGroupVisit } from "@/components/walk-in/group-member"
import { useAccessZones } from "@/hooks/use-access-zones"
import type { GroupVisitMember } from "@/components/walk-in/group-member"
import { PrintQROnSave } from "@/components/visitor/print-qr-on-save"
import { ChevronLeft, ChevronRight, MoreHorizontal, Pencil, Printer, UserPlus, Trash2 } from "lucide-react"
import { Link, useNavigate } from "react-router-dom"
import { getVisitorDetailPath } from "@/routes/config"
import { formatClockTime, formatDayMonthYear } from "@/lib/format-datetime"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"

const WalkInStep1VisitorDetails = lazy(() =>
  import("@/components/walk-in/step1-visitor-details").then((m) => ({ default: m.WalkInStep1VisitorDetails }))
)
const WalkInStep2DocumentsUpload = lazy(() =>
  import("@/components/walk-in/step2-documents-upload").then((m) => ({ default: m.WalkInStep2DocumentsUpload }))
)
const WalkInStep3VisitDetails = lazy(() =>
  import("@/components/walk-in/step3-visit-details").then((m) => ({ default: m.WalkInStep3VisitDetails }))
)
const WalkInStep4QRCodeGeneration = lazy(() =>
  import("@/components/walk-in/step4-qr-code-generation").then((m) => ({ default: m.WalkInStep4QRCodeGeneration }))
)

function getInitials(name: string) {
  const parts = name.trim().split(/\s+/).filter(Boolean)
  if (parts.length >= 2) return (parts[0][0] + parts[1][0]).toUpperCase()
  if (parts[0]) return parts[0].slice(0, 2).toUpperCase()
  return "??"
}

type RegistrationEntry = {
  id: number;
  name: string;
  initials: string;
  avatar: string;
  type: "Walk-In";
  department: string;
  status: "Checked In" | "Approved" | "Pending Docs" | "Draft" | "Sent";
  time: string;
  date: string;
  cnic: string;
  contact: string;
  visitPurpose: string;
  host: string;
  createdBy: string;
};

function mapVisitorToRegistration(visitor: VisitorRecord & Record<string, unknown>): RegistrationEntry {
  const name = visitor.full_name || "Unknown Visitor";
  const mobile = visitor.phone ?? (visitor as Record<string, unknown>).mobile_number ?? "";
  const email = visitor.email ?? (visitor as Record<string, unknown>).email_address ?? "";
  const contact = [String(mobile || ""), String(email || "")].filter(Boolean).join(" · ") || "—";
  const cnicRaw = visitor.cnic_number ?? (visitor as Record<string, unknown>).cnic_number;
  const cnic = cnicRaw != null && typeof cnicRaw === "string" ? cnicRaw : String(cnicRaw ?? "");
  const visitPurpose = (visitor as Record<string, unknown>).visit_purpose ?? (visitor as Record<string, unknown>).visitPurpose ?? "";
  const host = (visitor as Record<string, unknown>).host_officer_name ?? (visitor as Record<string, unknown>).hostFullName ?? (visitor as Record<string, unknown>).host_name ?? "";
  const regStatus = (visitor as Record<string, unknown>).registration_status as string | undefined;
  const status = regStatus === "draft" ? "Draft" : regStatus === "sent" ? "Sent" : regStatus === "approved" ? "Approved" : "Approved";
  return {
    id: visitor.id,
    name,
    initials: getInitials(name),
    avatar: getVisitorPhotoUrl(visitor as Record<string, unknown>) ?? "",
    type: "Walk-In",
    department: visitor.department_to_visit || "—",
    status,
    time: formatClockTime(visitor.created_at),
    date: formatDayMonthYear(visitor.created_at),
    cnic: cnic.trim() || "—",
    contact,
    visitPurpose: String(visitPurpose || "").trim() || "—",
    host: String(host || "").trim() || "—",
    createdBy: getVisitorCreatedBy(visitor),
  };
}

function getStatusStyle(status: string) {
  switch (status) {
    case "Checked In": return "bg-[#dbeafe] text-[#3b82f6]"
    case "Approved": return "bg-[#dcfce7] text-[#22c55e]"
    case "Sent": return "bg-[#dcfce7] text-[#22c55e]"
    case "Draft": return "bg-amber-100 text-amber-800 dark:bg-amber-900/30 dark:text-amber-400"
    case "Pending Docs": return "bg-[#fef9c3] text-[#ca8a04]"
    default: return "bg-muted text-muted-foreground"
  }
}

const initialFormData = {
  registrationType: "walk-in",
  visitorCategory: "new",
  visitorSearch: "",
  visitMode: "individual" as "individual" | "group",
  groupPartySize: 2,
  groupMembers: [] as GroupVisitMember[],
  visitorType: "individual",
  fullName: "",
  cnicPassport: "",
  cnicNumber: "",
  gender: "",
  passportNumber: "",
  nationality: "",
  dateOfBirth: "",
  mobileNumber: "",
  emailAddress: "",
  residentialAddress: "",
  organizationName: "",
  organizationType: "",
  ntnRegistrationNo: "",
  designation: "",
  officeAddress: "",
  vehicleType: "",
  vehicleNumber: "",
  vehicleRegistrationNo: "",
  licenseNo: "",
  licenseIssueDate: "",
  licenseExpiryDate: "",
  vehicleImages: [] as string[],
  visitorPhotos: [] as string[],
  photoCapture: "",
  visitorMinors: [] as {
    name: string
    relation: string
    gender: string
    cnicOrBForm: string
    passportNumber: string
    nationality: string
    dateOfBirth: string
    mobileNumber: string
    emailAddress: string
    residentialAddress: string
    photos?: string[]
  }[],
  visitPurpose: "",
  department: "",
  hostName: "",
  location: "",
  documentType: "",
  documentNo: "",
  issuingAuthority: "",
  expiryDate: "",
  frontImage: "",
  backImage: "",
  backImageFiles: [] as { dataUrl: string; name: string; size: string }[],
  supportDocType: "",
  applicationLetter: "",
  letterRefNo: "",
  additionalDocument: "",
  authorizationLetter: "",
  authorizationLetterFiles: [] as { dataUrl: string; name: string; size: string }[],
  nocDocument: "",
  nocDocumentFiles: [] as { dataUrl: string; name: string; size: string }[],
  uploadProcedure: "",
  qrCodeId: "",
  securityLevel: "",
  maxVisitDuration: "",
  allowedDepartments: "",
  allowedZones: "",
  additionalRemarks: "",
  escortMandatory: "yes",
  visitorRefNumber: "",
  visitDate: "",
  timeValidityStart: "",
  timeValidityEnd: "",
  accessZone: "",
  entryGate: "",
  expiryStatus: "",
  scanCount: "",
  generatedOn: "",
  generatedBy: "",
  preferredDate: "",
  preferredTimeSlot: "",
  departmentForSlot: "",
  slotDuration: "",
  hostId: "",
  hostFullName: "",
  hostDesignation: "",
  hostDepartment: "",
  hostEmail: "",
  hostContactNumber: "",
  priorityLevel: "normal",
  visitType: "",
  visitPurposeDescription: "",
  referenceNumber: "",
  watchlistCheckStatus: "",
  approverRequired: "",
  temporaryAccessGranted: "",
  guardRemarks: "",
}

function summarizeGroupMembers(members: GroupVisitMember[]): string {
  const names = members.map((m) => m.name.trim()).filter(Boolean)
  if (!names.length) return ""
  if (names.length <= 3) return names.join(", ")
  return `${names.slice(0, 2).join(", ")} +${names.length - 2} more`
}

export default function WalkInRegistrationPage() {
  const { toast } = useToast()
  useAccessZones()
  const queryClient = useQueryClient()
  const { data, isLoading, isError, error } = useQuery({
    queryKey: ["visitors", "walk-in"],
    queryFn: () => fetchVisitors("walk-in"),
  })
  const [sourceLocation, setSourceLocation] = useState(ALL_SOURCE_LOCATIONS)
  const locations = useSourceLocations()
  const visibleVisitors = (data ?? []).filter((v) => locations.matches(v.location_code, sourceLocation))
  const locationById = new Map(visibleVisitors.map((v) => [v.id, v.location_code]))
  const registrations = visibleVisitors.map(mapVisitorToRegistration)
  const tableColumns = 12 + (locations.enabled ? 1 : 0)
  const [showForm, setShowForm] = useState(false)
  const [currentStep, setCurrentStep] = useState(1)
  const navigate = useNavigate()
  const [deleteId, setDeleteId] = useState<number | null>(null)
  const [isDeleting, setIsDeleting] = useState(false)
  const [printQRData, setPrintQRData] = useState<{
    qrPayload: string
    visitorName: string
    visitorCNIC?: string
    accessZone?: string
    validFrom: string
    validTo: string
    qrCodeId?: string
    visitMode?: string
    groupPartySize?: number
    groupMemberSummary?: string
  } | null>(null)
  const [formData, setFormData] = useState({
    ...initialFormData,
  })
  const [editingDraftId, setEditingDraftId] = useState<number | null>(null)

  const updateFormData = (data: Partial<typeof formData>) => {
    setFormData((prev) => ({ ...prev, ...data }))
  }

  const buildPayload = (): Record<string, unknown> => ({
    visitor_type: formData.visitorType || "individual",
    full_name: formData.fullName || "Unknown Visitor",
    gender: formData.gender,
    cnic_number: formData.cnicNumber || formData.cnicPassport,
    passport_number: formData.passportNumber,
    nationality: formData.nationality,
    date_of_birth: formData.dateOfBirth,
    mobile_number: formData.mobileNumber,
    email_address: formData.emailAddress,
    residential_address: formData.residentialAddress,
    organization_name: formData.organizationName,
    organization_type: formData.organizationType,
    ntn_registration_no: formData.ntnRegistrationNo,
    designation: formData.designation,
    office_address: formData.officeAddress,
    vehicle_type: formData.vehicleType,
    vehicle_number: formData.vehicleNumber,
    vehicle_registration_no: formData.vehicleRegistrationNo,
    license_no: formData.licenseNo,
    license_issue_date: formData.licenseIssueDate,
    license_expiry_date: formData.licenseExpiryDate,
    vehicle_images: formData.vehicleImages ?? [],
    vehicle_image: (formData.vehicleImages?.length ? formData.vehicleImages[0] : undefined) ?? "",
    visitor_photos: formData.visitorPhotos ?? [],
    photo_capture: formData.photoCapture,
    captured_photo: (formData.visitorPhotos?.length ? formData.visitorPhotos[0] : formData.photoCapture) ?? "",
    profile_image: (formData.visitorPhotos?.length ? formData.visitorPhotos[0] : formData.photoCapture) ?? "",
    visitor_minors: formData.visitorMinors ?? [],
    visit_mode: formData.visitMode ?? "individual",
    group_party_size: formData.visitMode === "group" ? formData.groupPartySize : undefined,
    group_members: formData.visitMode === "group" ? formData.groupMembers ?? [] : [],
    visit_purpose: formData.visitPurpose,
    visit_purpose_description: formData.visitPurposeDescription,
    visit_type: formData.visitType,
    department_to_visit: formData.department || formData.departmentForSlot || "admin",
    host_officer_name: formData.hostFullName || formData.hostName,
    host_name: formData.hostName,
    host_id: formData.hostId,
    host_officer_designation: formData.hostDesignation,
    host_department: formData.hostDepartment,
    host_email: formData.hostEmail,
    host_contact_number: formData.hostContactNumber,
    preferred_visit_date: formData.preferredDate,
    preferred_time_slot: formData.preferredTimeSlot,
    department_for_slot: formData.departmentForSlot,
    slot_duration: formData.slotDuration,
    priority_level: formData.priorityLevel,
    visit_date: formData.visitDate,
    location: formData.location,
    document_type: formData.documentType,
    document_no: formData.documentNo,
    issuing_authority: formData.issuingAuthority,
    expiry_date: formData.expiryDate,
    front_image: formData.frontImage,
    back_image: formData.backImage,
    application_letter: formData.applicationLetter,
    letter_ref_no: formData.letterRefNo,
    additional_document: formData.additionalDocument,
    authorization_letter: formData.authorizationLetter,
    noc_document: formData.nocDocument,
    support_doc_type: formData.supportDocType,
    upload_procedure: formData.uploadProcedure,
    time_validity_start: formData.timeValidityStart,
    time_validity_end: formData.timeValidityEnd,
    access_zone: formData.accessZone,
    entry_gate: formData.entryGate,
    qr_code_id: formData.qrCodeId,
    visitor_ref_number: formData.visitorRefNumber,
    reference_number: formData.referenceNumber,
    security_level: formData.securityLevel,
    max_visit_duration: formData.maxVisitDuration,
    allowed_departments: formData.allowedDepartments,
    allowed_zones: formData.allowedZones,
    additional_remarks: formData.additionalRemarks,
    escort_mandatory: formData.escortMandatory,
    watchlist_check_status: formData.watchlistCheckStatus,
    guard_remarks: formData.guardRemarks,
    approver_required: formData.approverRequired,
    temporary_access_granted: formData.temporaryAccessGranted,
    expiry_status: formData.expiryStatus,
    scan_count: formData.scanCount,
    generated_on: formData.generatedOn,
    generated_by: formData.generatedBy,
  })

  useEffect(() => {
    if (!showForm || !editingDraftId) return
    getVisitor(editingDraftId, "walk-in").then((v: VisitorRecord | null) => {
      if (!v) return
      const draftForm = (v as Record<string, unknown>).draft_form_data
      if (draftForm && typeof draftForm === "object") {
        setFormData({ ...initialFormData, ...draftForm } as typeof formData)
      }
      setCurrentStep(1)
    })
  }, [showForm, editingDraftId])

  useEffect(() => {
    if (!showForm) return
    window.scrollTo({ top: 0, left: 0, behavior: "instant" })
  }, [showForm, currentStep])

  const persistDraft = async (closeForm = false) => {
    try {
      const payload = buildPayload()
      ;(payload as Record<string, unknown>).draft_form_data = formData
      if (editingDraftId != null) {
        const updated = await updateVisitor(editingDraftId, payload as Record<string, unknown>, "walk-in", { registrationStatus: "draft" })
        if (!updated) {
          toast({ title: "Could not save draft", variant: "destructive" })
          return
        }
        await queryClient.invalidateQueries({ queryKey: ["visitors", "walk-in"] })
        toast({
          title: closeForm ? "Draft updated" : "Progress saved",
          description: closeForm
            ? "Draft has been saved to the list."
            : "Your changes on this step have been saved.",
        })
      } else {
        const created = await saveDraftToStore(payload as Record<string, unknown>, "walk-in")
        setEditingDraftId(created.id)
        await queryClient.invalidateQueries({ queryKey: ["visitors", "walk-in"] })
        toast({
          title: "Draft saved",
          description: closeForm
            ? "Draft has been saved to the list. You can continue or submit later."
            : "Draft created. Continue with the remaining steps.",
        })
      }
      if (closeForm) {
        setEditingDraftId(null)
        setShowForm(false)
        setCurrentStep(1)
        setFormData({ ...initialFormData })
      }
    } catch (err) {
      toast({
        title: "Could not save draft",
        description: getErrorToastMessage(err),
        variant: "destructive",
      })
    }
  }

  const saveDraft = () => persistDraft(true)

  const validateStep = (step: number) => {
    switch (step) {
      case 1: {
        if (!formData.fullName.trim()) throw new Error("Full name is required")
        if (!formData.mobileNumber.trim()) throw new Error("Mobile number is required")
        if (!formData.cnicNumber.trim()) throw new Error("CNIC number is required")
        if (!(formData.visitorPhotos ?? []).length) throw new Error("Visitor photograph is required")
        if (formData.visitMode === "group") {
          const groupErr = validateGroupVisit(
            formData.groupPartySize,
            formData.groupMembers ?? [],
            formData.visitorPhotos ?? []
          )
          if (groupErr) throw new Error(groupErr)
        }
        break
      }
      case 2: {
        // No strict validation for documents, optional
        break
      }
      case 3: {
        // detailed validation is handled by Formik/Yup in the step component
        break
      }
      case 4: {
        if (!formData.accessZone.trim()) throw new Error("Access zone is required")
        if (!formData.timeValidityStart.trim() || !formData.timeValidityEnd.trim())
          throw new Error("Time validity start and end are required")
        break
      }
    }
  }

  const nextStep = () => {
    try {
      validateStep(currentStep)
      console.log(`Step ${currentStep} validation passed, advancing to step ${currentStep + 1}`)
      if (currentStep < 4) setCurrentStep(currentStep + 1)
    } catch (e) {
      console.error("Step validation failed:", e)
      toast({
        title: "Validation failed",
        description: getErrorToastMessage(e),
        variant: "destructive",
      })
    }
  }

  const prevStep = () => {
    if (currentStep > 1) setCurrentStep(currentStep - 1)
  }

  const createVisitorMutation = useMutation({
    mutationFn: (payload: Record<string, unknown>) => createVisitor(payload, "walk-in"),
    onSuccess: async (data) => {
      void enrollVisitorPhotosBestEffort(data.id, formData.visitorPhotos ?? [])
      await queryClient.invalidateQueries({ queryKey: ["visitors", "walk-in"] })
      toast({
        title: "Walk-In Registration saved",
        description: "Visitor has been added to the list.",
      })
      setShowForm(false)
      setCurrentStep(1)
      const validFrom = (formData.timeValidityStart || "00:00").trim() || "00:00"
      const validTo = (formData.timeValidityEnd || "23:59").trim() || "23:59"
      const qrPayload = buildVisitorQrPayload({
        name: data.full_name,
        cnic: data.cnic_number,
        id: data.id,
        validFrom,
        validTo,
        accessZone: formData.accessZone,
        qrCodeId: formData.qrCodeId || "",
        visitMode: formData.visitMode,
        groupPartySize: formData.groupPartySize,
        groupMembers: formData.groupMembers,
        mobileNumber: formData.mobileNumber,
      })
      setPrintQRData({
        qrPayload,
        visitorName: formData.fullName || data.full_name || "Visitor",
        visitorCNIC: formData.cnicPassport || formData.cnicNumber || data.cnic_number || "",
        accessZone: formData.accessZone,
        validFrom,
        validTo,
        qrCodeId: formData.qrCodeId || "",
        visitMode: formData.visitMode,
        groupPartySize: formData.visitMode === "group" ? formData.groupPartySize : undefined,
        groupMemberSummary:
          formData.visitMode === "group"
            ? summarizeGroupMembers(formData.groupMembers ?? [])
            : undefined,
      })
      setFormData({ ...initialFormData })
      setEditingDraftId(null)
    },
    onError: (mutationError) => {
      toast({
        title: "Save failed",
        description: getErrorToastMessage(mutationError),
        variant: "destructive",
      })
    },
  })

  const handleSubmit = async () => {
    try {
      const payload = buildPayload()
      if (editingDraftId != null) {
        ;(payload as Record<string, unknown>).draft_form_data = formData
        const updated = await updateVisitor(editingDraftId, payload, "walk-in", { registrationStatus: "sent" })
        if (!updated) {
          toast({ title: "Update failed", variant: "destructive" })
          return
        }
        void enrollVisitorPhotosBestEffort(updated.id, formData.visitorPhotos ?? [])
        await queryClient.invalidateQueries({ queryKey: ["visitors", "walk-in"] })
        toast({ title: "Registration sent", description: "Draft has been submitted and status updated." })
        setShowForm(false)
        setCurrentStep(1)
        const validFrom = (formData.timeValidityStart || "00:00").trim() || "00:00"
        const validTo = (formData.timeValidityEnd || "23:59").trim() || "23:59"
        const qrPayload = buildVisitorQrPayload({
          name: updated.full_name,
          cnic: updated.cnic_number,
          id: updated.id,
          validFrom,
          validTo,
          accessZone: formData.accessZone,
          qrCodeId: formData.qrCodeId || "",
          visitMode: formData.visitMode,
          groupPartySize: formData.groupPartySize,
          groupMembers: formData.groupMembers,
          mobileNumber: formData.mobileNumber,
        })
        setPrintQRData({
          qrPayload,
          visitorName: formData.fullName || updated.full_name || "Visitor",
          visitorCNIC: formData.cnicPassport || formData.cnicNumber || updated.cnic_number || "",
          accessZone: formData.accessZone,
          validFrom,
          validTo,
          qrCodeId: formData.qrCodeId || "",
          visitMode: formData.visitMode,
          groupPartySize: formData.visitMode === "group" ? formData.groupPartySize : undefined,
          groupMemberSummary:
            formData.visitMode === "group"
              ? summarizeGroupMembers(formData.groupMembers ?? [])
              : undefined,
        })
        setFormData({ ...initialFormData })
        setEditingDraftId(null)
      } else {
        createVisitorMutation.mutate(payload)
      }
    } catch (err) {
      toast({
        title: "Validation failed",
        description: getErrorToastMessage(err),
        variant: "destructive",
      })
    }
  }

  const handleCancelForm = () => {
    setShowForm(false)
    setCurrentStep(1)
    setFormData({ ...initialFormData })
    setEditingDraftId(null)
  }

  const handlePrintQR = () => {
    if (!formData.accessZone.trim()) {
      toast({
        title: "Access zone required",
        description: "Select an access zone before printing the visitor pass.",
        variant: "destructive",
      })
      return
    }
    const validFrom = (formData.timeValidityStart || "00:00").trim() || "00:00"
    const validTo = (formData.timeValidityEnd || "23:59").trim() || "23:59"
    const qrPayload = buildVisitorQrPayload({
      fullName: formData.fullName,
      cnicNumber: formData.cnicNumber || formData.cnicPassport,
      validFrom,
      validTo,
      qrCodeId: formData.qrCodeId || "",
      visitorRefNumber: formData.visitorRefNumber,
      visitDate: formData.visitDate,
      accessZone: formData.accessZone,
      entryGate: formData.entryGate,
      visitPurpose: formData.visitPurpose,
      department: formData.department,
      visitMode: formData.visitMode,
      groupPartySize: formData.groupPartySize,
      groupMembers: formData.groupMembers,
      mobileNumber: formData.mobileNumber,
    })
    setPrintQRData({
      qrPayload,
      visitorName: formData.fullName || "Visitor",
      visitorCNIC: formData.cnicPassport || formData.cnicNumber || "",
      accessZone: formData.accessZone,
      validFrom,
      validTo,
      qrCodeId: formData.qrCodeId || "",
      visitMode: formData.visitMode,
      groupPartySize: formData.visitMode === "group" ? formData.groupPartySize : undefined,
      groupMemberSummary:
        formData.visitMode === "group"
          ? summarizeGroupMembers(formData.groupMembers ?? [])
          : undefined,
    })
  }

  return (
    <div className="w-full px-4 sm:px-6">
      {/* Breadcrumb */}
      <nav className="text-base text-muted-foreground mb-6 flex flex-wrap items-center gap-x-2 gap-y-1" aria-label="Breadcrumb">
        <Link to="/" className="hover:text-foreground transition-colors">Home</Link>
        <span aria-hidden className="text-muted-foreground/70">/</span>
        <Link to="/walk-in-registration" className="hover:text-foreground transition-colors">Visitor Registration</Link>
        <span aria-hidden className="text-muted-foreground/70">/</span>
        <span className="text-[#3b82f6] font-medium" aria-current="page">
          {showForm ? "New Walk-In" : "Walk-In Registration"}
        </span>
      </nav>

      {!showForm ? (
        <>
          {/* Page header */}
          <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4 mb-8">
            <div className="min-w-0">
              <h1 className="text-[22px] font-bold tracking-tight text-foreground">Walk-In Registration</h1>
              <p className="text-base text-muted-foreground mt-1">
                View and manage walk-in registrations. Add a new visitor to start.
              </p>
            </div>
            <Button
              onClick={() => {
                setFormData({ ...initialFormData })
                setCurrentStep(1)
                setShowForm(true)
              }}
              className="bg-[#3b82f6] hover:bg-[#2563eb] text-white shrink-0 w-full sm:w-auto"
            >
              <UserPlus className="w-4 h-4 mr-2" />
              New Walk-In Registration
            </Button>
          </div>

          {/* Recent registrations */}
          <div className="rounded-xl border border-border bg-card shadow-sm overflow-hidden">
            <div className="px-4 sm:px-6 py-4 border-b border-border bg-muted/30 flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
              <div>
                <h2 className="text-[22px] font-bold text-foreground">Recent Registrations</h2>
                <p className="text-base text-muted-foreground mt-0.5">Click a row to view details or use the menu for actions.</p>
              </div>
              {locations.enabled && (
                <SourceLocationSelect value={sourceLocation} onChange={setSourceLocation} options={locations.options} />
              )}
            </div>
            <div className="overflow-x-auto">
              <table className="w-full min-w-160">
                    <thead>
                      <tr className="border-b border-border bg-muted/20">
                        <th className="text-left px-4 py-3.5 text-xs font-semibold text-muted-foreground uppercase tracking-wider">Visitor Name</th>
                        {locations.enabled && (
                          <th className="text-left px-4 py-3.5 text-xs font-semibold text-muted-foreground uppercase tracking-wider">Location</th>
                        )}
                        <th className="text-left px-4 py-3.5 text-xs font-semibold text-muted-foreground uppercase tracking-wider hidden md:table-cell">Type</th>
                        <th className="text-left px-4 py-3.5 text-xs font-semibold text-muted-foreground uppercase tracking-wider hidden lg:table-cell">Department</th>
                        <th className="text-left px-4 py-3.5 text-xs font-semibold text-muted-foreground uppercase tracking-wider hidden xl:table-cell">CNIC / ID</th>
                        <th className="text-left px-4 py-3.5 text-xs font-semibold text-muted-foreground uppercase tracking-wider hidden lg:table-cell">Contact</th>
                        <th className="text-left px-4 py-3.5 text-xs font-semibold text-muted-foreground uppercase tracking-wider hidden xl:table-cell">Visit Purpose</th>
                        <th className="text-left px-4 py-3.5 text-xs font-semibold text-muted-foreground uppercase tracking-wider hidden xl:table-cell">Host</th>
                        <th className="text-left px-4 py-3.5 text-xs font-semibold text-muted-foreground uppercase tracking-wider">Status</th>
                        <th className="text-left px-4 py-3.5 text-xs font-semibold text-muted-foreground uppercase tracking-wider hidden lg:table-cell">Created by</th>
                        <th className="text-left px-4 py-3.5 text-xs font-semibold text-muted-foreground uppercase tracking-wider hidden sm:table-cell">Date</th>
                        <th className="text-left px-4 py-3.5 text-xs font-semibold text-muted-foreground uppercase tracking-wider hidden sm:table-cell">Time</th>
                        <th className="text-right px-4 py-3.5 text-xs font-semibold text-muted-foreground uppercase tracking-wider w-18">Action</th>
                      </tr>
                    </thead>
                    <tbody>
                      {isLoading ? (
                        <tr className="border-b border-border last:border-0">
                          <td colSpan={tableColumns} className="px-4 py-6 text-center text-sm text-muted-foreground">
                            Loading registrations…
                          </td>
                        </tr>
                      ) : isError ? (
                        <tr className="border-b border-border last:border-0">
                          <td colSpan={tableColumns} className="px-4 py-6 text-center text-sm text-destructive">
                            {error instanceof Error ? error.message : "Failed to load registrations."}
                          </td>
                        </tr>
                      ) : registrations.length === 0 ? (
                        <tr className="border-b border-border last:border-0">
                          <td colSpan={tableColumns} className="px-4 py-6 text-center text-sm text-muted-foreground">
                            No registrations found.
                          </td>
                        </tr>
                      ) : (
                        registrations.map((reg) => (
                          <tr
                            key={reg.id}
                            className="border-b border-border last:border-0 hover:bg-muted/30 cursor-pointer"
                            onClick={() => navigate(getVisitorDetailPath(reg.id))}
                          >
                            <td className="px-4 py-3">
                              <div className="flex items-center gap-3">
                                <Avatar className="h-8 w-8">
                                  <AvatarImage src={reg.avatar || "/placeholder.svg"} />
                                  <AvatarFallback className="text-xs">{reg.initials}</AvatarFallback>
                                </Avatar>
                                <span className="text-sm font-medium text-foreground">{reg.name}</span>
                              </div>
                            </td>
                            {locations.enabled && (
                              <td className="px-4 py-3 whitespace-nowrap">
                                <span className="text-sm text-muted-foreground">{locations.labelFor(locationById.get(reg.id))}</span>
                              </td>
                            )}
                            <td className="px-4 py-3 hidden md:table-cell">
                              <span className="text-sm text-muted-foreground">{reg.type}</span>
                            </td>
                            <td className="px-4 py-3 hidden lg:table-cell">
                              <span className="text-sm text-muted-foreground">{reg.department || "—"}</span>
                            </td>
                            <td className="px-4 py-3 hidden xl:table-cell">
                              <span className="text-sm text-muted-foreground font-mono">{reg.cnic}</span>
                            </td>
                            <td className="px-4 py-3 hidden lg:table-cell max-w-[140px] truncate" title={reg.contact}>
                              <span className="text-sm text-muted-foreground">{reg.contact}</span>
                            </td>
                            <td className="px-4 py-3 hidden xl:table-cell max-w-[120px] truncate" title={reg.visitPurpose}>
                              <span className="text-sm text-muted-foreground">{reg.visitPurpose}</span>
                            </td>
                            <td className="px-4 py-3 hidden xl:table-cell max-w-[120px] truncate" title={reg.host}>
                              <span className="text-sm text-muted-foreground">{reg.host}</span>
                            </td>
                            <td className="px-4 py-3">
                              <span className={`inline-flex px-2.5 py-1 rounded-full text-xs font-medium ${getStatusStyle(reg.status)}`}>
                                {reg.status}
                              </span>
                            </td>
                            <td className="px-4 py-3 hidden lg:table-cell">
                              <span className="text-sm text-muted-foreground">{reg.createdBy}</span>
                            </td>
                            <td className="px-4 py-3 hidden sm:table-cell">
                              <span className="text-sm text-muted-foreground">{reg.date}</span>
                            </td>
                            <td className="px-4 py-3 hidden sm:table-cell">
                              <span className="text-sm text-muted-foreground">{reg.time}</span>
                            </td>
                            <td className="px-4 py-3 text-right" onClick={(e) => e.stopPropagation()}>
                              <DropdownMenu>
                                <DropdownMenuTrigger asChild>
                                  <button
                                    type="button"
                                    className="p-1 rounded hover:bg-muted transition-colors"
                                    aria-label="Actions"
                                  >
                                    <MoreHorizontal className="h-4 w-4 text-muted-foreground" />
                                  </button>
                                </DropdownMenuTrigger>
                                <DropdownMenuContent align="end">
                                  <DropdownMenuItem onClick={() => navigate(getVisitorDetailPath(reg.id))}>
                                    View details
                                  </DropdownMenuItem>
                                  {reg.status === "Draft" && (
                                    <DropdownMenuItem
                                      onClick={() => {
                                        setEditingDraftId(reg.id)
                                        setShowForm(true)
                                      }}
                                    >
                                      <Pencil className="h-4 w-4 mr-2" />
                                      Edit draft
                                    </DropdownMenuItem>
                                  )}
                                  <DropdownMenuItem
                                    onClick={() => setDeleteId(reg.id)}
                                    className="text-destructive focus:text-destructive"
                                  >
                                    <Trash2 className="h-4 w-4 mr-2" />
                                    Delete
                                  </DropdownMenuItem>
                                  <DropdownMenuItem
                                    onClick={async () => {
                                      try {
                                        const v = await getVisitor(reg.id, "walk-in")
                                        if (!v) {
                                          toast({ title: "Visitor not found", variant: "destructive" })
                                          return
                                        }
                                        const vZone = String(v.access_zone ?? "")
                                        const vRec = v as Record<string, unknown>
                                        const visitMode = String(vRec.visit_mode ?? vRec.visitMode ?? "individual")
                                        const groupMembers = (vRec.group_members ?? vRec.groupMembers ?? []) as GroupVisitMember[]
                                        const groupPartySize = Number(vRec.group_party_size ?? vRec.groupPartySize ?? 0) || undefined
                                        const qrPayload = buildVisitorQrPayload({
                                          name: v.full_name,
                                          cnic: v.cnic_number,
                                          id: v.id,
                                          validFrom: "00:00",
                                          validTo: "23:59",
                                          accessZone: vZone,
                                          visitMode,
                                          groupPartySize,
                                          groupMembers,
                                        })
                                        setPrintQRData({
                                          qrPayload,
                                          visitorName: v.full_name ?? reg.name,
                                          visitorCNIC: v.cnic_number ?? "",
                                          accessZone: vZone,
                                          validFrom: "00:00",
                                          validTo: "23:59",
                                          qrCodeId: undefined,
                                          visitMode,
                                          groupPartySize: visitMode === "group" ? groupPartySize : undefined,
                                          groupMemberSummary:
                                            visitMode === "group"
                                              ? summarizeGroupMembers(groupMembers)
                                              : undefined,
                                        })
                                      } catch (e) {
                                        toast({
                                          title: "Failed to load visitor",
                                          description: getErrorToastMessage(e),
                                          variant: "destructive",
                                        })
                                      }
                                    }}
                                  >
                                    <Printer className="h-4 w-4 mr-2" />
                                    Print QR
                                  </DropdownMenuItem>
                                </DropdownMenuContent>
                              </DropdownMenu>
                            </td>
                          </tr>
                        ))
                      )}
                    </tbody>
                  </table>
                </div>
              </div>
            </>
          ) : null}
          <AlertDialog open={deleteId != null} onOpenChange={(open) => !open && setDeleteId(null)}>
            <AlertDialogContent>
              <AlertDialogHeader>
                <AlertDialogTitle>Delete visitor?</AlertDialogTitle>
                <AlertDialogDescription>
                  This will permanently remove this visitor record. This action cannot be undone.
                </AlertDialogDescription>
              </AlertDialogHeader>
              <AlertDialogFooter>
                <AlertDialogCancel disabled={isDeleting}>Cancel</AlertDialogCancel>
                <AlertDialogAction
                  className="bg-destructive text-destructive-foreground hover:bg-destructive/90"
                  disabled={isDeleting}
                  onClick={async (e) => {
                    e.preventDefault()
                    if (deleteId == null) return
                    setIsDeleting(true)
                    try {
                      await deleteVisitor(deleteId, "walk-in")
                      await queryClient.invalidateQueries({ queryKey: ["visitors", "walk-in"] })
                      toast({ title: "Visitor deleted", description: "The visitor has been removed." })
                      setDeleteId(null)
                    } catch (err) {
                      toast({
                        title: "Delete failed",
                        description: getErrorToastMessage(err),
                        variant: "destructive",
                      })
                    } finally {
                      setIsDeleting(false)
                    }
                  }}
                >
                  {isDeleting ? "Deleting…" : "Delete"}
                </AlertDialogAction>
              </AlertDialogFooter>
            </AlertDialogContent>
          </AlertDialog>
          {printQRData && (
            <PrintQROnSave
              qrPayload={printQRData.qrPayload}
              visitorName={printQRData.visitorName}
              visitorCNIC={printQRData.visitorCNIC}
              accessZone={printQRData.accessZone}
              validFrom={printQRData.validFrom}
              validTo={printQRData.validTo}
              qrCodeId={printQRData.qrCodeId}
              visitMode={printQRData.visitMode}
              groupPartySize={printQRData.groupPartySize}
              groupMemberSummary={printQRData.groupMemberSummary}
              onDone={() => setPrintQRData(null)}
            />
          )}
          {showForm ? (
            <>
              <div className="mb-6">
                <h1 className="text-[22px] font-bold tracking-tight text-foreground">Walk-in Registration</h1>
                <p className="text-base text-muted-foreground mt-1">
                  Complete the registration fields for a new visit.
                </p>
              </div>

              <WalkInStepIndicator currentStep={currentStep} />

              <div className="bg-card rounded-xl border border-border shadow-sm p-4 sm:p-6 mt-6">
                <Suspense fallback={<p className="text-sm text-muted-foreground py-8 text-center">Loading form…</p>}>
                {currentStep === 1 && (
                  <WalkInStep1VisitorDetails
                    formData={{
                      visitorCategory: formData.visitorCategory,
                      visitorSearch: formData.visitorSearch,
                      visitorType: formData.visitorType,
                      fullName: formData.fullName,
                      gender: formData.gender,
                      cnicNumber: formData.cnicNumber || formData.cnicPassport,
                      passportNumber: formData.passportNumber,
                      nationality: formData.nationality,
                      dateOfBirth: formData.dateOfBirth,
                      mobileNumber: formData.mobileNumber,
                      emailAddress: formData.emailAddress,
                      residentialAddress: formData.residentialAddress,
                      organizationName: formData.organizationName,
                      organizationType: formData.organizationType,
                      ntnRegistrationNo: formData.ntnRegistrationNo,
                      designation: formData.designation,
                      officeAddress: formData.officeAddress,
                      vehicleType: formData.vehicleType,
                      vehicleNumber: formData.vehicleNumber,
                      vehicleRegistrationNo: formData.vehicleRegistrationNo,
                      licenseNo: formData.licenseNo,
                      licenseIssueDate: formData.licenseIssueDate,
                      licenseExpiryDate: formData.licenseExpiryDate,
                      vehicleImages: formData.vehicleImages ?? [],
                      visitorPhotos: formData.visitorPhotos ?? [],
                      photoCapture: formData.photoCapture,
                      visitMode: formData.visitMode ?? "individual",
                      groupPartySize: formData.groupPartySize ?? 2,
                      groupMembers: formData.groupMembers ?? [],
                      visitorMinors: formData.visitorMinors ?? [],
                    }}
                    updateFormData={(data) => {
                      updateFormData({
                        ...data,
                        ...(data.cnicNumber !== undefined && { cnicPassport: data.cnicNumber }),
                      })
                    }}
                    onCancel={handleCancelForm}
                    onReset={() => {
                      setFormData({ ...initialFormData })
                    }}
                    onSaveAndContinue={nextStep}
                    onSaveToDraft={saveDraft}
                  />
                )}
                {currentStep === 2 && (
                  <WalkInStep2DocumentsUpload
                    formData={{
                      frontImage: formData.frontImage,
                      backImage: formData.backImage,
                      backImageFiles: formData.backImageFiles ?? [],
                      applicationLetter: formData.applicationLetter,
                      additionalDocument: formData.additionalDocument,
                      authorizationLetter: formData.authorizationLetter ?? "",
                      authorizationLetterFiles: formData.authorizationLetterFiles ?? [],
                      nocDocument: formData.nocDocument ?? "",
                      nocDocumentFiles: formData.nocDocumentFiles ?? [],
                    }}
                    updateFormData={(data) => updateFormData(data)}
                    onCancel={handleCancelForm}
                    onReset={() => setFormData({ ...initialFormData })}
                    onPrevious={prevStep}
                    onSaveToDraft={() => persistDraft(false)}
                    onSaveAndContinue={nextStep}
                  />
                )}
                {currentStep === 3 && (
                  <WalkInStep3VisitDetails
                    formData={{
                      visitPurpose: formData.visitPurpose,
                      visitPurposeDescription: formData.visitPurposeDescription,
                      department: formData.department,
                      departmentForSlot: formData.departmentForSlot,
                      hostFullName: formData.hostFullName,
                      hostDesignation: formData.hostDesignation,
                      hostDepartment: formData.hostDepartment,
                      hostEmail: formData.hostEmail,
                      hostContactNumber: formData.hostContactNumber,
                      preferredDate: formData.preferredDate,
                      preferredTimeSlot: formData.preferredTimeSlot,
                      slotDuration: formData.slotDuration,
                      priorityLevel: formData.priorityLevel,
                      location: formData.location,
                      securityLevel: formData.securityLevel,
                      allowedDepartments: formData.allowedDepartments,
                      allowedZones: formData.allowedZones,
                      entryGate: formData.entryGate,
                      maxVisitDuration: formData.maxVisitDuration,
                      timeValidityStart: formData.timeValidityStart,
                      timeValidityEnd: formData.timeValidityEnd,
                      additionalRemarks: formData.additionalRemarks,
                      escortMandatory: formData.escortMandatory,
                    }}
                    updateFormData={(data) => updateFormData(data)}
                    onCancel={handleCancelForm}
                    onReset={() => setFormData({ ...initialFormData })}
                    onPrevious={prevStep}
                    onSaveToDraft={() => persistDraft(false)}
                    onSaveAndContinue={nextStep}
                  />
                )}
                {currentStep === 4 && (
                  <WalkInStep4QRCodeGeneration
                    formData={{
                      ...formData,
                      cnicNumber: formData.cnicNumber || formData.cnicPassport,
                    }}
                    updateFormData={(data) => updateFormData(data)}
                    onCancel={handleCancelForm}
                    onReset={() => setFormData({ ...initialFormData })}
                    onPrevious={prevStep}
                    onPrint={handlePrintQR}
                    onFinish={handleSubmit}
                  />
                )}
                </Suspense>
              </div>

              {currentStep > 1 && currentStep !== 2 && currentStep !== 3 && currentStep !== 4 && (
                <div className="flex flex-col-reverse sm:flex-row sm:items-center sm:justify-end gap-4 mt-6 pt-6 border-t border-border">
                  <Button variant="outline" onClick={prevStep} className="border-border shrink-0">
                    <ChevronLeft className="w-4 h-4 sm:mr-1" />
                    Previous
                  </Button>
                  {currentStep < 4 ? (
                    <Button onClick={nextStep} className="bg-[#3b82f6] hover:bg-[#2563eb] text-white shrink-0">
                      Next
                      <ChevronRight className="w-4 h-4 sm:ml-1" />
                    </Button>
                  ) : (
                    <Button
                      onClick={handleSubmit}
                      disabled={createVisitorMutation.isPending}
                      className="bg-[#3b82f6] hover:bg-[#2563eb] text-white shrink-0"
                    >
                      {createVisitorMutation.isPending ? "Submitting…" : "Submit"}
                      <ChevronRight className="w-4 h-4 ml-1" />
                    </Button>
                  )}
                </div>
              )}
            </>
          ) : null}
    </div>
  )
}