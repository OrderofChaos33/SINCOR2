# SINCOR — Iowa sales tax setup

*Prepared 11 December 2026 from Iowa Department of Revenue guidance. This is operational information, not legal or tax advice; have a CPA confirm the SKU treatment before the first taxable sale.*

## The threshold you're thinking of does not apply to SINCOR

Iowa's $100,000 threshold is the **remote seller** economic nexus rule. It applies to sellers with no physical presence in Iowa. SINCOR is an Iowa business with an office in Clinton, so the Department's own guidance is explicit: "The economic nexus threshold does not apply to sellers with a physical presence in Iowa." An Iowa-based retailer must collect on taxable sales regardless of revenue or transaction count.

The other threshold that feels similar is the **$1,200 use-tax** rule: a business that owes at least $1,200 a year in use tax on its own purchases must register and report. That is a tax on what the business buys, not a threshold for collecting tax on what it sells.

If your other business buys inventory and resells it, the reason you don't pay tax at purchase is a **resale certificate**, not a threshold. You still collect from the customer on the first sale.

## Is SaaS taxable in Iowa?

Yes, generally. Since 1 January 2019 Iowa taxes:

- prewritten and custom software, delivered physically or electronically;
- specified digital products (digital books, templates, images, software applications);
- software as a service (vendor-hosted software accessed over the internet);
- storage of electronic files, information services, and services that install, maintain, or upgrade those products.

But there is a **commercial-enterprise exemption** (Iowa Code section 423.3(104)). Sales of SaaS, prewritten software, specified digital products, storage, and information services are exempt when bought by a commercial enterprise and used exclusively by it. "Commercial enterprise" includes for-profit businesses, insurance companies, financial institutions, and professions such as medical, dental, law, and farming. The buyer must give you an exemption certificate.

So the practical rule for SINCOR:

| What you sell | Iowa treatment | What to do |
|---|---|---|
| 30-day agent plans (SaaS) | Taxable to consumers; exempt to businesses with a certificate | Collect 7% unless a certificate is on file |
| Digital template packs, AI agent bundles | Specified digital products: taxable to consumers; exempt to businesses with a certificate | Same |
| B2B deployment and compliance packs | Consulting/deployment services are not enumerated services | Generally not taxable; confirm scope with CPA |
| $497 website build | Custom service, not an enumerated service | Generally not taxable |
| Web hosting | DOR says traditional web hosting is not a taxable service | Not taxable |
| x402 API calls (sanctions screen, KYA score) | Small; possibly an information service | Treat as taxable or absorb until CPA rules |
| Marketplace fee on third-party sales | Marketplace facilitator rules may apply if SINCOR facilitates and processes payment | Keep SINCOR out of the third-party money path |

Most of the $100k plan is services and agency deals, which are likely outside Iowa sales tax. The recurring SaaS plans and digital packs are the taxable part, and most business buyers will be exempt with a certificate.

## Apply for the permit

1. Go to **GovConnectIowa** (govconnect.iowa.gov) and create a business account if you don't have one.
2. Apply for a **Sales and Use Tax Permit**. There is no fee.
3. Have ready: LLC legal name and Iowa address, EIN, entity type, owner identification, business activity (NAICS), date sales began, and an estimate of monthly taxable sales.
4. Register the Clinton location. The combined rate is **7%** (6% state plus 1% Clinton local option) — confirm the current local rate with the Department's rate lookup before configuring checkout, because local option rates change.
5. File frequency: **monthly** once you collect $1,200 or more in tax per year; **annual** below that. Monthly returns are due the last day of the following month.
6. File zero returns even in months with no taxable sales. A permit with no filings is how notices start.

If you later sell into other states, the **Streamlined Sales Tax Registration System** lets you register for Iowa and 20-plus other states in one application. Iowa is an SST member.

## After the permit

- Set `SINCOR_TAX_RATE=0.07` and `SINCOR_TAX_LABEL=Iowa sales tax` in Railway. PayPal orders will carry a tax line and verify the taxed total; `/buy` will show the tax note.
- For card payments, configure Stripe Tax registrations and set `STRIPE_AUTOMATIC_TAX=true` so Stripe calculates by billing address.
- Put the exemption certificate in the intake flow and store the signed form before fulfillment. No certificate, no exemption.
- Open a separate tax savings account and sweep the tax collected monthly. Do not spend it.
- Keep sales records, exemption certificates, and returns for at least three years.
- Reconcile PayPal and Stripe 1099-K gross amounts against booked revenue.
- The LLC still files an Iowa income tax return (IA 1065 or IA 1120S depending on the federal election); that is a CPA item, separate from sales tax.

## Where to verify

- Remote seller threshold and the in-state rule: https://revenue.iowa.gov/taxes/tax-guidance/sales-use-excise-tax/remote-sellers-marketplace-facilitators
- SaaS, digital products, and the commercial-enterprise exemption: https://revenue.iowa.gov/taxes/tax-guidance/sales-use-excise-tax/taxation-specified-digital-products-software-and-related-services
- Filing frequency: https://revenue.iowa.gov/taxes/file-my-taxes/business-taxes/filing-frequency-return-due-dates
- Permit changes and monthly filing: https://revenue.iowa.gov/taxes/tax-guidance/sales-use-excise-tax/sales-and-use-tax-permit-return-filing-and-payment-changes
- Local option rates: https://revenue.iowa.gov/taxes/tax-guidance/sales-use-excise-tax/local-option-sales-tax-lost
