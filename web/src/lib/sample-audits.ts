export interface SampleAudit {
  slug: string;
  businessName: string;
  category: string;
  location: string;
  websiteUrl: string;
  platform: string;
  finalScore: number;
  priority: "Hot" | "Warm" | "Cold";
  seoScore: number;
  seoHealth: string;
  visualScore: number;
  visualHealth: string;
  opportunityScore: number;
  estimatedDealValue: string;
  outreachAngle: string;
  contact: {
    phone: string;
    phoneSource: string;
    phoneConfidence: number;
    email: string;
    emailSource: string;
    emailConfidence: number;
    ownerName?: string;
    address: string;
  };
  dimensions: Array<{ name: string; score: number; reason: string }>;
  opportunities: Array<{
    label: string;
    score: number;
    severity: string;
    impact: string;
    services: string[];
    evidence: string[];
  }>;
  seoPages: Array<{
    url: string;
    status: number;
    title: string;
    metaDescription: string;
    viewportMeta: boolean;
    schemaOrg: boolean;
    score: number;
  }>;
  visualFindings: string[];
}

export const SAMPLE_AUDITS: SampleAudit[] = [
  {
    slug: "acme-plumbing-austin",
    businessName: "Acme Plumbing & Drain Co.",
    category: "Plumber",
    location: "Austin, TX",
    websiteUrl: "https://acme-plumbing-austin.example.com",
    platform: "WordPress (Legacy Theme)",
    finalScore: 88,
    priority: "Hot",
    seoScore: 41,
    seoHealth: "Poor",
    visualScore: 46,
    visualHealth: "Poor",
    opportunityScore: 91,
    estimatedDealValue: "$4,500 Rebuild + $800/mo Local SEO",
    outreachAngle:
      "Lead with a 30-second mobile teardown showing horizontal overflow on iPhone and missing service-area meta descriptions costing emergency call volume.",
    contact: {
      phone: "+1 (512) 555-0194",
      phoneSource: "tel_link",
      phoneConfidence: 0.9,
      email: "dispatch@acme-plumbing-austin.example.com",
      emailSource: "json_ld",
      emailConfidence: 1.0,
      ownerName: "Marcus Alvarez",
      address: "4210 S Congress Ave, Austin, TX 78745",
    },
    dimensions: [
      {
        name: "SEO Gap",
        score: 92,
        reason: "3/4 pages lack meta descriptions, no LocalBusiness JSON-LD schema, H1 missing on services page.",
      },
      {
        name: "Visual & Mobile Debt",
        score: 89,
        reason: "Mobile viewport overflows horizontally by 48px; tap CTA invisible above fold.",
      },
      {
        name: "Outreach Reachability",
        score: 95,
        reason: "Verified dispatch email from JSON-LD + click-to-call tel: header + owner name recovered.",
      },
      {
        name: "Tech Modernity",
        score: 76,
        reason: "Dated WordPress theme using jQuery 1.12 and render-blocking slider assets.",
      },
    ],
    opportunities: [
      {
        label: "Mobile Conversion & Responsive Rebuild",
        score: 91,
        severity: "high",
        impact: "Emergency plumbing traffic is >70% mobile; fixing viewport overflow and sticky call bar captures lost leads.",
        services: ["Responsive Next.js / WordPress Rebuild", "Sticky Emergency CTA Bar"],
        evidence: [
          "Mobile scrollWidth exceeds innerWidth on /",
          "Zero high-contrast booking CTAs detected above fold on 390x844 capture",
        ],
      },
      {
        label: "Local SEO & Service Area Schema",
        score: 86,
        severity: "high",
        impact: "Adding Austin neighborhood pages and LocalBusiness schema increases Google Map Pack impressions.",
        services: ["On-Page SEO Cleanup", "LocalBusiness JSON-LD", "XML Sitemap & Canonical Fix"],
        evidence: [
          "3 of 4 crawled pages missing meta descriptions",
          "No Plumber Schema.org structured data detected",
        ],
      },
    ],
    seoPages: [
      {
        url: "/",
        status: 200,
        title: "Home - Acme Plumbing",
        metaDescription: "(missing)",
        viewportMeta: false,
        schemaOrg: false,
        score: 38,
      },
      {
        url: "/emergency-services",
        status: 200,
        title: "Services",
        metaDescription: "(missing)",
        viewportMeta: false,
        schemaOrg: false,
        score: 34,
      },
      {
        url: "/contact",
        status: 200,
        title: "Contact Acme Plumbing Austin",
        metaDescription: "Call Acme Plumbing in Austin TX",
        viewportMeta: true,
        schemaOrg: false,
        score: 56,
      },
    ],
    visualFindings: [
      "Horizontal scroll detected on mobile viewport (390px)",
      "Low body-text WCAG contrast ratio (3.1:1) in footer hours block",
      "2 hero gallery images failed naturalWidth > 0 check",
    ],
  },
  {
    slug: "bella-dental-denver",
    businessName: "Bella Smile Dental Studio",
    category: "Dentist",
    location: "Denver, CO",
    websiteUrl: "https://bella-dental-denver.example.com",
    platform: "Wix Classic",
    finalScore: 81,
    priority: "Hot",
    seoScore: 54,
    seoHealth: "Fair",
    visualScore: 58,
    visualHealth: "Fair",
    opportunityScore: 83,
    estimatedDealValue: "$6,000 Custom Booking Experience",
    outreachAngle:
      "Pitch streamlined online hygiene booking + ADA/WCAG contrast compliance to replace slow Wix embeds.",
    contact: {
      phone: "+1 (303) 555-0148",
      phoneSource: "schema",
      phoneConfidence: 0.85,
      email: "care@bella-dental-denver.example.com",
      emailSource: "mailto",
      emailConfidence: 0.9,
      address: "1720 Wazee St, Denver, CO 80202",
    },
    dimensions: [
      {
        name: "Conversion Friction",
        score: 84,
        reason: "Appointment button links to an unstyled external PDF intake form instead of instant booking.",
      },
      {
        name: "SEO Gap",
        score: 78,
        reason: "Duplicate H1 headings on cosmetic dentistry pages and missing image alt tags on 11 photos.",
      },
      {
        name: "Outreach Reachability",
        score: 90,
        reason: "Direct front-desk email verified via mailto link + Google Maps profile verified.",
      },
    ],
    opportunities: [
      {
        label: "Direct Patient Booking Funnel",
        score: 83,
        severity: "high",
        impact: "Replacing PDF intake with mobile web booking improves new-patient conversion immediately.",
        services: ["Booking Flow UX", "ADA Contrast Remediation", "Wix to Next.js Migration"],
        evidence: ["11 images missing alt text", "Sub-optimal CTA prominence above fold"],
      },
    ],
    seoPages: [
      {
        url: "/",
        status: 200,
        title: "Bella Smile Dental Studio | Denver",
        metaDescription: "Family and cosmetic dentistry in downtown Denver.",
        viewportMeta: true,
        schemaOrg: false,
        score: 61,
      },
      {
        url: "/veneers",
        status: 200,
        title: "Porcelain Veneers",
        metaDescription: "(missing)",
        viewportMeta: true,
        schemaOrg: false,
        score: 48,
      },
    ],
    visualFindings: [
      "Header navigation wraps onto 2 rows on mobile devices",
      "Small 11px body caption size detected inside insurance table",
    ],
  },
  {
    slug: "summit-roofing-phoenix",
    businessName: "Summit Ridge Roofing",
    category: "Roofing Contractor",
    location: "Phoenix, AZ",
    websiteUrl: "https://summit-roofing-phoenix.example.com",
    platform: "Static HTML",
    finalScore: 76,
    priority: "Warm",
    seoScore: 49,
    seoHealth: "Poor",
    visualScore: 63,
    visualHealth: "Fair",
    opportunityScore: 79,
    estimatedDealValue: "$3,800 Lead-Gen Funnel + Estimate Form",
    outreachAngle:
      "Offer a storm-inspection quote funnel and HTTPS/canonical fix where non-www routes currently miss sitemap indexing.",
    contact: {
      phone: "+1 (602) 555-0122",
      phoneSource: "visible_text",
      phoneConfidence: 0.7,
      email: "estimates@summit-roofing-phoenix.example.com",
      emailSource: "mailto",
      emailConfidence: 0.9,
      address: "810 E Camelback Rd, Phoenix, AZ 85014",
    },
    dimensions: [
      {
        name: "SEO Gap",
        score: 82,
        reason: "Missing XML sitemap and canonical tags across regional service pages.",
      },
      {
        name: "Lead Capture",
        score: 77,
        reason: "No interactive storm quote form; visitors must copy a raw email address.",
      },
    ],
    opportunities: [
      {
        label: "Quote Funnel & Technical SEO Foundation",
        score: 79,
        severity: "medium",
        impact: "Captures high-intent Phoenix homeowners comparing roof inspection quotes after monsoon season.",
        services: ["Multi-Step Quote Form", "Technical SEO Cleanup"],
        evidence: ["sitemap.xml returned 404", "No structured contact form detected"],
      },
    ],
    seoPages: [
      {
        url: "/",
        status: 200,
        title: "Summit Ridge Roofing Phoenix AZ",
        metaDescription: "Residential and commercial roof replacement in Maricopa County.",
        viewportMeta: true,
        schemaOrg: false,
        score: 52,
      },
    ],
    visualFindings: [
      "Single accent color palette with outdated stock hero framing",
      "Strong above-the-fold phone visibility on desktop",
    ],
  },
];

export function getSampleAudit(slug: string): SampleAudit | undefined {
  return SAMPLE_AUDITS.find((s) => s.slug === slug);
}
