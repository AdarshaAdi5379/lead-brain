export interface ApiEnvelope<T> {
  success: boolean;
  data: T | null;
  error: string | null;
  meta: Record<string, unknown> | null;
}

export interface WorkspaceSummary {
  id: string;
  name: string;
  slug: string;
  plan_tier: string;
  credit_balance: number;
  role?: string | null;
}

export interface MePayload {
  user_id: string | null;
  email: string | null;
  workspace_id: string;
  role: string;
  auth_type: string;
  workspace: WorkspaceSummary | null;
  workspaces: WorkspaceSummary[];
}

export interface WorkspaceMember {
  user_id: string;
  email: string;
  full_name?: string | null;
  role: string;
  created_at?: string | null;
}

export interface ApiKeyRecord {
  id: string;
  name: string;
  key_prefix: string;
  token?: string;
  revoked_at?: string | null;
  created_at?: string | null;
}

export interface JobRecord {
  id: string;
  workspace_id: string;
  job_type: string;
  status: string;
  total_items: number;
  processed_items: number;
  failed_items: number;
  error?: string | null;
  params: Record<string, unknown>;
  created_at?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
}

export interface JobEvent {
  event_id?: number;
  job_id?: string;
  stage?: string;
  status?: string;
  total?: number;
  processed?: number;
  failed?: number;
  message?: string;
  seed_url?: string | null;
  business_name?: string | null;
  error?: string | null;
  timestamp?: string;
  extra?: Record<string, unknown>;
}

export interface LeadSummary {
  verified_social?: string | null;
  website_assessment?: string | null;
  website_confidence?: string;
  assessed_at?: string | null;
  enrichment_status?: string | null;
  source?: string | null;
  address?: string | null;
  latitude?: number | null;
  longitude?: number | null;
  id: number;
  business_name: string | null;
  website_url: string | null;
  phone: string | null;
  email: string | null;
  city: string | null;
  state: string | null;
  country: string | null;
  category: string | null;
  platform: string | null;
  score: number | null;
  priority: string | null;
  final_score: number | null;
  priority_label: string | null;
  seo_score: number | null;
  seo_health: string | null;
  visual_score: number | null;
  visual_health: string | null;
  top_opportunity: string | null;
  opportunity_score: number | null;
  technologies: string[];
  email_source?: string | null;
  email_confidence?: number | null;
  phone_source?: string | null;
  phone_confidence?: number | null;
  visual_weak_mobile?: boolean;
  status?: string;
  outreach_sent: boolean;
  extracted_at: string | null;
}

export interface TechDetection {
  id?: number;
  technology_name: string;
  category: string;
  confidence: number;
  evidence?: string[];
}

export interface SeoPageAudit {
  id?: number;
  url: string;
  page_type?: string | null;
  health?: string | null;
  status_code?: number | null;
  title?: string | null;
  title_present?: number | boolean | null;
  title_length?: number | null;
  meta_description?: string | null;
  meta_description_present?: number | boolean | null;
  meta_description_length?: number | null;
  h1_text?: string | null;
  h1_count?: number | null;
  canonical_url?: string | null;
  canonical_present?: number | boolean | null;
  word_count?: number | null;
  image_count?: number | null;
  images_missing_alt?: number | null;
  images_missing_alt_count?: number | null;
  has_viewport_meta?: number | boolean | null;
  viewport_present?: number | boolean | null;
  has_schema_org?: number | boolean | null;
  json_ld_present?: number | boolean | null;
  seo_score?: number | null;
  score?: number | null;
  issues?: string[];
}

export interface SeoSeverityItem {
  code: string;
  severity: string;
  reason: string;
  fix?: string;
}

export interface SeoAudit {
  id?: number;
  site_score: number;
  overall_health: string;
  total_pages_audited?: number;
  has_ssl?: boolean | number;
  has_robots_txt?: boolean | number;
  robots_txt_detected?: boolean | number;
  has_sitemap_xml?: boolean | number;
  sitemap_detected?: boolean | number;
  issues?: string[];
  severity_summary?: SeoSeverityItem[];
  pages?: SeoPageAudit[];
}

export interface VisualPageAudit {
  id?: number;
  url: string;
  page_type: string;
  visual_score: number;
  layout_quality?: number;
  readability_quality?: number;
  branding_quality?: number;
  mobile_quality?: number;
  conversion_quality?: number;
  screenshot_path?: string | null;
  mobile_screenshot_path?: string | null;
  screenshot_url?: string | null;
  mobile_screenshot_url?: string | null;
  issues?: string[];
  strengths?: string[];
}

export interface VisualAudit {
  id?: number;
  visual_score: number;
  visual_health_label: string;
  summary?: string | null;
  llm_summary?: string | null;
  total_pages_audited?: number;
  pages_with_weak_mobile_signal?: number;
  pages_with_clutter_signal?: number;
  pages_with_weak_cta_signal?: number;
  pages?: VisualPageAudit[];
}

export interface ScoreDetail {
  final_score: number;
  priority_label: string;
  dimension_scores?: Record<string, number>;
  discovery_quality_score?: number | null;
  contactability_score?: number | null;
  technical_health_score?: number | null;
  seo_health_score?: number | null;
  content_strength_score?: number | null;
  trust_professionalism_score?: number | null;
  outreach_potential_score?: number | null;
  visual_presentation_score?: number | null;
  dimension_reasons?: Record<string, string[]>;
  top_positive_reasons?: string[];
  top_negative_reasons?: string[];
  recommended_outreach_angle?: string;
}

export interface OpportunityItem {
  category: string;
  label: string;
  score: number;
  severity: string;
  confidence: number;
  evidence: string[];
  recommended_services: string[];
  business_impact: string;
  implementation_effort: string;
}

export interface OutreachContext {
  business?: Record<string, string>;
  location?: Record<string, string>;
  services?: string[];
  contact?: Record<string, string>;
  social_presence?: Record<string, string>;
  opening_hours?: string | null;
  lead_score?: number | null;
  priority?: string | null;
  recommended_outreach_angle?: string | null;
  top_seo_issues?: string[];
  top_visual_issues?: string[];
  opportunity_summary?: {
    count: number;
    opportunity_score: number;
    top_opportunity: string | null;
    recommended_services: string[];
  };
  business_summary?: string | null;
  reachability?: Record<string, unknown>;
}

export interface LeadDetail {
  lead: Record<string, unknown> & {
    website_confidence?: string;
    id: number;
    business_name?: string | null;
    website_url?: string | null;
    phone?: string | null;
    email?: string | null;
    phone_source?: string | null;
    email_source?: string | null;
    phone_confidence?: number | null;
    email_confidence?: number | null;
    address?: string | null;
    city?: string | null;
    state?: string | null;
    country?: string | null;
    postal_code?: string | null;
    category?: string | null;
    platform?: string | null;
    complexity?: string | null;
    load_speed?: string | null;
    owner_name?: string | null;
    opening_hours?: string | null;
    contact_page_url?: string | null;
    contact_form_url?: string | null;
    google_maps_url?: string | null;
    facebook_url?: string | null;
    instagram_url?: string | null;
    linkedin_url?: string | null;
    twitter_url?: string | null;
    youtube_url?: string | null;
    whatsapp_url?: string | null;
    service_areas?: string[];
    outreach_sent?: boolean | number;
    notes?: string | null;
    status?: string | null;
    enrichment_status?: string | null;
  };
  detections: TechDetection[];
  seo: SeoAudit | null;
  visual: VisualAudit | null;
  score: ScoreDetail | null;
  opportunities: OpportunityItem[];
  resolved_evidence?: Record<
    string,
    {
      status?: string;
      value?: string | null;
      candidates?: Array<{
        value?: string;
        method?: string;
        source_count?: number;
        score?: number;
      }>;
    }
  >;
  observations?: Array<{
    field?: string;
    value?: string;
    method?: string;
    source_url?: string;
    observed_at?: string;
  }>;
  outreach_context?: OutreachContext | null;
}

export interface CrmRow {
  lead_id: number;
  business_name: string | null;
  category: string | null;
  city: string | null;
  state: string | null;
  website_url: string | null;
  phone: string | null;
  email: string | null;
  platform: string | null;
  lead_score: number | null;
  seo_score: number | null;
  visual_score: number | null;
  opportunity_score: number | null;
  priority_label: string | null;
  recommended_outreach_angle: string | null;
  best_contact_method: string | null;
  status: string;
  last_contacted: string | null;
  next_follow_up: string | null;
  assigned_to: string | null;
  notes: string | null;
}

export interface MapPinProperties {
  lead_id: number;
  business_name: string | null;
  category: string | null;
  city: string | null;
  state: string | null;
  website_url: string | null;
  phone: string | null;
  email: string | null;
  lead_score: number;
  priority: string | null;
  top_opportunity: string | null;
}

export interface MapFeature {
  type: "Feature";
  geometry: {
    type: "Point";
    coordinates: [number, number];
  };
  properties: MapPinProperties;
}

export interface MapFeatureCollection {
  type: "FeatureCollection";
  features: MapFeature[];
}

export interface SearchResult {
  lead_id: number;
  business_name: string | null;
  website_url: string | null;
  category: string | null;
  city: string | null;
  state: string | null;
  platform: string | null;
  lead_score: number | null;
  priority?: string | null;
  priority_label?: string | null;
  seo_score: number | null;
  visual_score: number | null;
  opportunity_score: number | null;
  top_opportunity?: string | null;
  similarity?: number | null;
  keyword_score?: number | null;
  combined_score?: number | null;
  final_rank_score?: number | null;
  top_reasons?: string[];
  snippet?: string;
}

export interface CreditLedgerEntry {
  id: string;
  delta: number;
  balance_after: number;
  reason: string;
  created_at: string | null;
}

export interface BillingSummary {
  managed?: {
    origin: string;
    consent_origin: string | null;
    owner: boolean;
    can_manage: boolean;
    has_customer: boolean;
    requests: number;
    pack: number;
    plans: Record<string, number>;
    limits: { batch: number; active_jobs: number; requests: number };
  };
  workspace_id: string;
  plan_tier: string;
  credit_balance: number;
  quotas?: {
    monthly_credits: number;
    monthly_chat_quota: number;
    max_pages_per_site: number;
    max_job_llm_cost_usd: number;
    bulk_llm_model: string;
  };
  chat_usage?: {
    used: number;
    limit: number;
    remaining: number;
  };
  subscription: {
    id: string;
    provider: string;
    plan_tier: string;
    status: string;
    monthly_credits: number;
  } | null;
  recent_ledger: CreditLedgerEntry[];
}

export interface ExportResult {
  artifact_key: string;
  location: string;
  download_url: string;
  api_download_path?: string;
  row_count: number;
}
