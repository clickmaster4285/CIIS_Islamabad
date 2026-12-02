"use client"

import { useState } from "react"
import { ModulePageLayout } from "@/components/dashboard/module-page-layout"
import { Card, CardContent, CardTitle } from "@/components/ui/card"
import { Label } from "@/components/ui/label"
import { Input } from "@/components/ui/input"
import { Switch } from "@/components/ui/switch"
import { Slider } from "@/components/ui/slider"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible"
import { ScrollArea } from "@/components/ui/scroll-area"
import { ChevronDown, Box, User, Activity } from "lucide-react"

const FPS_OPTIONS = ["5", "10", "15", "20", "30"]

export default function AiModelsPage() {
  const [confidenceThreshold, setConfidenceThreshold] = useState(80)
  const [recognitionThreshold, setRecognitionThreshold] = useState(85)

  return (
    <ModulePageLayout
      title="AI Models — AI Detection & Analytics"
      description="Required = Yes means mandatory. Field Type defines input widget. Developer Notes = implementation context."
      breadcrumbs={[{ label: "AI Analytics" }, { label: "AI Models" }]}
    >
      <ScrollArea className="h-[calc(100vh-10rem)]">
        <div className="space-y-6 pb-6">
          {/* Object Detection */}
          <Card>
            <Collapsible defaultOpen>
              <CollapsibleTrigger className="w-full px-6 py-4 flex items-center justify-between hover:bg-muted/50">
                <CardTitle className="text-base flex items-center gap-2"><Box className="h-4 w-4" /> Object Detection</CardTitle>
                <ChevronDown className="h-4 w-4" />
              </CollapsibleTrigger>
              <CollapsibleContent>
                <CardContent className="pt-0 space-y-4">
                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
                    {["Person", "Mobile phone", "Person using phone"].map((label) => (
                      <div key={label} className="flex items-center justify-between">
                        <Label className="text-sm">Enable {label.replace("/", " / ")} detection</Label>
                        <Switch />
                      </div>
                    ))}
                  </div>
                  <div><Label className="text-sm">Detection confidence threshold (50–99%) * Default 80%</Label><Slider value={[confidenceThreshold]} onValueChange={([v]) => setConfidenceThreshold(v)} min={50} max={99} className="mt-1" /><span className="text-sm">{confidenceThreshold}%</span></div>
                  <div><Label className="text-sm">Max objects per frame (default 10)</Label><Input type="number" defaultValue={10} className="w-24 h-8" /></div>
                  <div><Label className="text-sm">Frame processing rate (FPS, default 15)</Label><Select><SelectTrigger className="w-24 h-8"><SelectValue /></SelectTrigger><SelectContent>{FPS_OPTIONS.map((f) => <SelectItem key={f} value={f}>{f}</SelectItem>)}</SelectContent></Select></div>
                </CardContent>
              </CollapsibleContent>
            </Collapsible>
          </Card>

          {/* Face Recognition */}
          <Card>
            <Collapsible>
              <CollapsibleTrigger className="w-full px-6 py-4 flex items-center justify-between hover:bg-muted/50">
                <CardTitle className="text-base flex items-center gap-2"><User className="h-4 w-4" /> Face Recognition</CardTitle>
                <ChevronDown className="h-4 w-4" />
              </CollapsibleTrigger>
              <CollapsibleContent>
                <CardContent className="pt-0 space-y-4">
                  <div className="flex items-center justify-between"><Label className="text-sm">Enable face detection</Label><Switch /></div>
                  <div className="flex items-center justify-between"><Label className="text-sm">Enable face recognition *</Label><Switch defaultChecked /></div>
                  <div><Label className="text-sm">Recognition threshold (50–99%) * Default 85%</Label><Slider value={[recognitionThreshold]} onValueChange={([v]) => setRecognitionThreshold(v)} min={50} max={99} className="mt-1" /><span className="text-sm">{recognitionThreshold}%</span></div>
                  <div><Label className="text-sm">Min face size (px, default 80)</Label><Input type="number" defaultValue={80} className="w-24 h-8" /></div>
                  {["Age estimation", "Gender estimation", "Mask detection", "Liveness check (anti-spoofing)", "Gait recognition"].map((l) => (
                    <div key={l} className="flex items-center justify-between"><Label className="text-sm">Enable {l}</Label><Switch /></div>
                  ))}
                </CardContent>
              </CollapsibleContent>
            </Collapsible>
          </Card>

          {/* Behavior Analysis */}
          <Card>
            <Collapsible>
              <CollapsibleTrigger className="w-full px-6 py-4 flex items-center justify-between hover:bg-muted/50">
                <CardTitle className="text-base flex items-center gap-2"><Activity className="h-4 w-4" /> Behavior Analysis</CardTitle>
                <ChevronDown className="h-4 w-4" />
              </CollapsibleTrigger>
              <CollapsibleContent>
                <CardContent className="pt-0 space-y-4">
                  {["Fighting", "Fall", "Harassing", "Loitering", "Crowd analysis", "Unusual movement", "Unlawful dumping", "Wrong direction"].map((b) => (
                    <div key={b} className="flex items-center justify-between"><Label className="text-sm">Enable {b.toLowerCase()} detection</Label><Switch /></div>
                  ))}
                  <div><Label className="text-sm">Loitering time threshold (sec, default 10)</Label><Input type="number" defaultValue={10} className="w-24 h-8" /></div>
                  <div><Label className="text-sm">Crowd size threshold (persons, default 10)</Label><Input type="number" defaultValue={10} className="w-24 h-8" /></div>
                </CardContent>
              </CollapsibleContent>
            </Collapsible>
          </Card>
        </div>
      </ScrollArea>
    </ModulePageLayout>
  )
}
