// n8n Code node, Run Once for All Items. Replace the placeholders with Meta ad IDs.
const ads = new Map([
  ["REPLACE_PIVOT_AD_ID", { offer: "Pivot", template: "pivot_lead_intro", language: "en" }],
  ["REPLACE_INTERNSHIP_AD_ID", { offer: "Internship", template: "internship_lead_intro", language: "en" }],
]);

return $input.all().map((item, index) => {
  const lead = { ...item.json };
  const ad = typeof lead.meta_ad_id === "string" && /^\d+$/.test(lead.meta_ad_id)
    ? ads.get(lead.meta_ad_id)
    : undefined;
  if (ad) {
    lead.offer_label = ad.offer;
  }
  const canSend = ad && lead.whatsapp_allowed === true && /^\+[1-9][0-9]{1,14}$/.test(lead.phone);
  const firstName = String(lead.name ?? "").trim().split(/\s+/)[0] || "there";
  return {
    json: {
      lead,
      template_name: canSend ? ad.template : "",
      template_language: canSend ? ad.language : "",
      whatsapp_payload: canSend ? {
        messaging_product: "whatsapp",
        to: lead.phone.slice(1),
        type: "template",
        template: {
          name: ad.template,
          language: { code: ad.language },
          components: [{ type: "body", parameters: [{ type: "text", text: firstName }] }],
        },
      } : null,
    },
    pairedItem: { item: index },
  };
});
