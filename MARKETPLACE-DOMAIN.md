This is a great domain model for a community-driven export marketplace. Here's a complete breakdown of how regulations, categories, compliance, and products should work together.

---

## The Real-World Context

Think of this like a **farm-to-export pipeline**. Community vendors (local farmers, artisans, processors) list products. International buyers submit bulk requests. Before a vendor's products are visible to international buyers, they must pass the regulations tied to their product categories — food safety, packaging standards, labelling laws, etc.

---

## Sample Regulations

These are the kinds of regulations an export-focused agricultural/artisan marketplace would enforce:

```python
# Regulations to seed into the database

REGULATIONS = [
    # ── Food Safety ───────────────────────────────────────────────
    {
        "title": "NAFDAC Product Registration",
        "slug": "nafdac-registration",
        "description": "All food and agricultural products must be registered "
                       "with NAFDAC and carry a valid registration number before "
                       "listing for sale or export.",
        "category": RegulationCategory.HEALTH,
        "is_mandatory": True,
        "auto_assess": True,
    },
    {
        "title": "Phytosanitary Certificate",
        "slug": "phytosanitary-certificate",
        "description": "Fresh produce, grains, and plant-based products must have "
                       "a valid phytosanitary certificate issued by NAQS confirming "
                       "the product is free from pests and diseases.",
        "category": RegulationCategory.HEALTH,
        "is_mandatory": True,
        "auto_assess": False,
    },
    {
        "title": "Aflatoxin Level Compliance",
        "slug": "aflatoxin-compliance",
        "description": "Groundnuts, maize, cassava, and related products must meet "
                       "EU aflatoxin limits (B1 ≤ 2 ppb, total ≤ 4 ppb) confirmed "
                       "by an accredited laboratory test report.",
        "category": RegulationCategory.HEALTH,
        "is_mandatory": True,
        "auto_assess": False,
    },
    # ── Packaging ─────────────────────────────────────────────────
    {
        "title": "Export-Grade Packaging Standard",
        "slug": "export-packaging-standard",
        "description": "Products must be packaged in export-grade materials that "
                       "prevent contamination and meet destination-country import "
                       "packaging requirements (e.g. EU, UK, US FDA).",
        "category": RegulationCategory.PACKAGING,
        "is_mandatory": True,
        "auto_assess": False,
    },
    {
        "title": "Tamper-Evident Sealing",
        "slug": "tamper-evident-sealing",
        "description": "Processed food products must use tamper-evident seals or "
                       "packaging to ensure product integrity during transit.",
        "category": RegulationCategory.PACKAGING,
        "is_mandatory": False,   # advisory for domestic, mandatory for export
        "auto_assess": False,
    },
    # ── Labelling ─────────────────────────────────────────────────
    {
        "title": "Bilingual Product Labelling",
        "slug": "bilingual-labelling",
        "description": "Export products must carry labels in English plus the "
                       "official language of the primary destination country. "
                       "Labels must include: product name, ingredients, net weight, "
                       "production/expiry date, country of origin, and vendor contact.",
        "category": RegulationCategory.LABELLING,
        "is_mandatory": True,
        "auto_assess": False,
    },
    {
        "title": "Nutritional Information Panel",
        "slug": "nutritional-info-panel",
        "description": "Processed and semi-processed food products must carry a "
                       "nutritional information panel conforming to Codex Alimentarius "
                       "or destination-country standards.",
        "category": RegulationCategory.LABELLING,
        "is_mandatory": False,
        "auto_assess": False,
    },
    # ── Other / Trade ─────────────────────────────────────────────
    {
        "title": "Certificate of Origin",
        "slug": "certificate-of-origin",
        "description": "Vendors must be able to provide a Certificate of Origin "
                       "issued by the Nigerian Export Promotion Council (NEPC) or "
                       "the relevant Chamber of Commerce for any export shipment.",
        "category": RegulationCategory.OTHER,
        "is_mandatory": True,
        "auto_assess": False,
    },
    {
        "title": "Organic Certification",
        "slug": "organic-certification",
        "description": "Vendors wishing to list products as organic must hold a "
                       "valid organic certification from an accredited body "
                       "(e.g. ECOCERT, Control Union). Advisory — unlabelled "
                       "products may still be listed without this.",
        "category": RegulationCategory.OTHER,
        "is_mandatory": False,
        "auto_assess": False,
    },
]
```

---

## Sample Categories + Which Regulations Apply

This is your `CategoryRegulation` M2M — which regulations are mandatory per product category:

```
┌─────────────────────────┬──────────────────────────────────────────────────────┐
│ Category                │ Linked Regulations (mandatory unless noted)          │
├─────────────────────────┼──────────────────────────────────────────────────────┤
│ Fresh Produce           │ Phytosanitary Certificate                            │
│ (yams, plantain,        │ NAFDAC Registration                                  │
│  vegetables, fruits)    │ Export-Grade Packaging                               │
│                         │ Certificate of Origin                                │
│                         │ Bilingual Labelling                                  │
├─────────────────────────┼──────────────────────────────────────────────────────┤
│ Grains & Cereals        │ Phytosanitary Certificate                            │
│ (maize, rice, millet,   │ Aflatoxin Compliance ← critical for this category   │
│  sorghum)               │ NAFDAC Registration                                  │
│                         │ Export-Grade Packaging                               │
│                         │ Certificate of Origin                                │
│                         │ Bilingual Labelling                                  │
├─────────────────────────┼──────────────────────────────────────────────────────┤
│ Processed Foods         │ NAFDAC Registration                                  │
│ (palm oil, groundnut    │ Nutritional Info Panel (advisory)                    │
│  paste, dried fish,     │ Tamper-Evident Sealing                               │
│  spice blends)          │ Export-Grade Packaging                               │
│                         │ Bilingual Labelling                                  │
│                         │ Certificate of Origin                                │
├─────────────────────────┼──────────────────────────────────────────────────────┤
│ Nuts & Legumes          │ Aflatoxin Compliance ← critical for this category   │
│ (groundnuts, cashews,   │ Phytosanitary Certificate                            │
│  soybeans, sesame)      │ NAFDAC Registration                                  │
│                         │ Export-Grade Packaging                               │
│                         │ Certificate of Origin                                │
│                         │ Bilingual Labelling                                  │
├─────────────────────────┼──────────────────────────────────────────────────────┤
│ Artisan & Craft         │ Certificate of Origin                                │
│ (woven goods, pottery,  │ Export-Grade Packaging (advisory)                   │
│  carvings, textiles)    │ Organic Certification (advisory, if claimed)         │
├─────────────────────────┼──────────────────────────────────────────────────────┤
│ Herbal & Wellness       │ NAFDAC Registration ← strictly enforced             │
│ (dried herbs, teas,     │ Bilingual Labelling                                  │
│  natural remedies)      │ Nutritional Info Panel                               │
│                         │ Tamper-Evident Sealing                               │
│                         │ Certificate of Origin                                │
└─────────────────────────┴──────────────────────────────────────────────────────┘
```

---

## How the Compliance Flow Works End-to-End

```
1. VENDOR REGISTERS
   └─ User creates account → applies for Vendor profile
   └─ status = PENDING

2. STAFF APPROVES VENDOR
   └─ status → APPROVED
   └─ System auto-creates VendorCompliance rows for every active
      Regulation where auto_assess=True
      e.g. NAFDAC Registration → VendorCompliance(status=PENDING)

3. VENDOR LISTS A PRODUCT
   └─ Product assigned to Category e.g. "Grains & Cereals"
   └─ System checks CategoryRegulation for that category
   └─ For each mandatory Regulation linked to that category:
        if VendorCompliance.status != PASSED:
            product.is_listed = False   ← hidden from buyers
        else:
            product.is_listed = True    ← visible to buyers

4. STAFF ASSESSES COMPLIANCE
   └─ Vendor submits documents (lab reports, certificates)
   └─ Staff reviews and updates:
        VendorCompliance.status = PASSED | FAILED | WAIVED
        VendorCompliance.assessed_by = staff_user
        VendorCompliance.assessed_at = now()
        VendorCompliance.notes = "Lab report ref #XYZ verified"

5. ON COMPLIANCE PASSED
   └─ Signal/service checks: are ALL mandatory regulations
      for this vendor's product categories now passed?
   └─ If yes → product.is_listed = True (auto-relist)
   └─ Vendor gets notified

6. ON COMPLIANCE FAILED
   └─ All products in affected categories → is_listed = False
   └─ Vendor notified with staff notes explaining why

7. INTERNATIONAL BUYER SUBMITS BULK REQUEST
   └─ BulkRequest created with BulkRequestItems
   └─ Only products where is_listed=True are purchasable
   └─ Staff can attach Certificate of Origin, phytosanitary
      docs to the BulkRequest response
   └─ Status flow: pending → under_review → quoted → accepted → fulfilled
```

---

## Concrete Example

A community vendor **Amaka's Farm** wants to sell **groundnut paste** and **raw groundnuts**:

```
Vendor: Amaka's Farm (status=PENDING)
  ↓ Staff approves
Vendor: Amaka's Farm (status=APPROVED)

Auto-created VendorCompliance rows:
  - NAFDAC Registration       → PENDING
  (auto_assess=True on this regulation)

Staff also manually creates:
  - Aflatoxin Compliance      → PENDING  (Nuts & Legumes + Processed Foods)
  - Phytosanitary Certificate → PENDING  (Nuts & Legumes)
  - Export-Grade Packaging    → PENDING
  - Certificate of Origin     → PENDING
  - Bilingual Labelling       → PENDING

Products listed:
  - "Raw Groundnuts 25kg"     → Category: Nuts & Legumes → is_listed=False
  - "Groundnut Paste 500g"    → Category: Processed Foods → is_listed=False

Amaka submits NAFDAC cert + lab aflatoxin report:
  Staff updates:
    NAFDAC Registration    → PASSED
    Aflatoxin Compliance   → PASSED
    Bilingual Labelling    → PASSED
    Export-Grade Packaging → PASSED

  Still pending:
    Phytosanitary Certificate → PENDING  ← blocks Raw Groundnuts
    Certificate of Origin     → PENDING  ← blocks both

  Result:
    "Groundnut Paste 500g" → all mandatory regs for Processed Foods PASSED
                           → is_listed = True ✅
    "Raw Groundnuts 25kg"  → Phytosanitary still PENDING
                           → is_listed = False ❌

  Phytosanitary + CoO approved:
    "Raw Groundnuts 25kg"  → is_listed = True ✅

International buyer submits BulkRequest:
  Items: [Raw Groundnuts 25kg × 200, Groundnut Paste 500g × 500]
  Status: pending → under_review → quoted (staff attaches CoO + phyto docs)
        → accepted → fulfilled
```

This gives your community vendors a clear, guided path to export readiness while protecting international buyers with verified compliance records.
