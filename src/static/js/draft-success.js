import { forgetManualKey } from "./dashboard/draft-storage.js";

const receipt = document.getElementById("submitted-draft");
if (receipt) forgetManualKey(receipt.dataset.owner, receipt.dataset.id);
