// UI copy only. Suggestions are starting points shown on an empty chat; they do not
// influence how questions are answered (the backend is fully metadata-driven).
export const APP_NAME = "Rasayu Data Assistant";

export const SUGGESTIONS: { title: string; question: string }[] = [
  { title: "Registrations", question: "How many patients registered in each clinic last month?" },
  { title: "Visits", question: "Show the number of visits per month for the last 6 months" },
  { title: "Medicines", question: "What are the 10 most prescribed medicines in DWC visits?" },
  { title: "Demographics", question: "What is the average BMI of DWC patients by gender?" },
];

export const TABLE_PAGE_SIZE = 50;
