// n8n Code node, Run Once for All Items. Supports the trigger output and Meta webhook envelopes.
return $input.all().flatMap((item, index) => {
  const payload = item.json.body ?? item.json;
  const values = Array.isArray(payload.entry)
    ? payload.entry.flatMap((entry) => (entry.changes ?? [])
        .filter((change) => change.field === "messages")
        .map((change) => change.value))
    : [payload.value ?? payload];

  return values.flatMap((value) => (value?.messages ?? [])
    .filter((message) => message.type === "text" && typeof message.id === "string"
      && typeof message.from === "string" && /^\+?[1-9][0-9]{1,14}$/.test(message.from)
      && typeof message.text?.body === "string" && message.text.body.trim())
    .map((message) => ({
      json: {
        whatsapp_number: "+" + message.from.replace(/^\+/, ""),
        message_id: message.id,
        text: message.text.body,
        phone_number_id: value.metadata?.phone_number_id ?? "",
      },
      pairedItem: { item: index },
    })));
});
