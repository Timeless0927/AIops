import type { components } from "@/api/schema"
import { request, write } from "@/api/transport"

export type InvestigationAnalysis = components["schemas"]["DshInvestigationAnalysis"]
export type InvestigationAnalysisInput = components["schemas"]["DshInvestigationInput"]
export type InvestigationAnalysisSubmission = components["schemas"]["DshInvestigationSubmission"]

const analysisPath = (investigationId: string) => `/api/v1/investigations/${encodeURIComponent(investigationId)}/analysis`

export function getInvestigationAnalysis(investigationId: string, signal?: AbortSignal) {
  return request<components["schemas"]["DshInvestigationAnalysisResponse"]>(analysisPath(investigationId), {signal})
    .then((response) => response.analysis)
}

export function submitInvestigationAnalysisInput(investigationId: string, input: InvestigationAnalysisInput) {
  return write<components["schemas"]["DshInvestigationSubmissionResponse"]>(`${analysisPath(investigationId)}/inputs`, "POST", input)
    .then((response) => response.submission)
}
