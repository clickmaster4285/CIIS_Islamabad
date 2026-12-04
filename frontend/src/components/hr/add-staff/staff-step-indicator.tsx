const steps = [
  { number: 1, labelLines: ["Personal", "Information"] },
  { number: 2, labelLines: ["Upload", "Documents"] },
  { number: 3, labelLines: ["Login", "Access"] },
]

const ACTIVE_BLUE = "#3366FF"

export function StaffStepIndicator({ currentStep = 1 }: { currentStep?: number }) {
  return (
    <div
      style={{
        width: "100%",
        display: "flex",
        justifyContent: "center",
        padding: "12px 56px",
        background: "#f8f9fa",
      }}
    >
      <div
        style={{
          position: "relative",
          display: "flex",
          alignItems: "flex-start",
          width: "100%",
          maxWidth: 800,
        }}
      >
        <div
          style={{
            position: "absolute",
            left: 0,
            right: 0,
            top: 13,
            height: 2,
            backgroundColor: "#d9d9d9",
            zIndex: 0,
          }}
        />
        <div
          style={{
            position: "absolute",
            left: 0,
            top: 13,
            height: 2,
            width: `${((currentStep - 0.5) / steps.length) * 100}%`,
            backgroundColor: ACTIVE_BLUE,
            zIndex: 0,
          }}
        />

        {steps.map((step) => {
          const isActive = currentStep === step.number
          const isCompleted = currentStep > step.number
          const isActiveOrCompleted = isActive || isCompleted

          return (
            <div
              key={step.number}
              style={{
                flex: 1,
                display: "flex",
                flexDirection: "column",
                alignItems: "center",
                position: "relative",
                zIndex: 1,
              }}
            >
              <div
                style={{
                  width: 28,
                  height: 28,
                  borderRadius: "50%",
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "center",
                  flexShrink: 0,
                  backgroundColor: isActiveOrCompleted ? ACTIVE_BLUE : "#fff",
                  border: isActiveOrCompleted ? "none" : "1.5px solid #d9d9d9",
                }}
              >
                <span
                  style={{
                    fontSize: 12,
                    fontWeight: 600,
                    color: isActiveOrCompleted ? "#fff" : "#adb5bd",
                    letterSpacing: "0.01em",
                  }}
                >
                  {String(step.number).padStart(2, "0")}
                </span>
              </div>

              <div
                style={{
                  marginTop: 4,
                  textAlign: "center",
                  fontSize: 13,
                  lineHeight: 1.3,
                  fontWeight: isActive ? 600 : 400,
                  color: isActive ? ACTIVE_BLUE : "#6c757d",
                }}
              >
                {step.labelLines.join(" ")}
              </div>
            </div>
          )
        })}
      </div>
    </div>
  )
}

