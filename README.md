# Family-Meal-Planner
AI generated code
<img width="1920" height="760" alt="example-meals-one-month" src="https://github.com/user-attachments/assets/502a2e15-33a5-40f5-8b05-760991ee5186" />

-------------
How it behaves

Planning: the pool is every meal you have. It checks 21 days before and after the range, so a month planned today still fits with the month before or after it.
Leftovers: a meal with Leftovers = Yes reserves the next day as “Leftovers from <Meal>“. That day adds nothing to the shopping list.
Small pool: if you have too few meals to avoid repeats, it reuses the meal served longest ago and tells you.
Variety: I added a light rule that avoids the same category two days running when it can.
Plan meals: you can plan the month shown or one week. It either fills only the empty days or replaces everything in the range.
Editing: tap a day to change it. You can pick a meal, mark it as leftovers, add a note like “Eating out”, clear the day, or ask for another meal at random. Changing a meal that had leftovers frees the next day again.
Shopping list: each week runs Monday to Sunday and merges duplicate ingredients, ignoring case and simple plurals. Amounts are optional: “500 g beef” and “2 onions” are added up per unit. Each week row in the calendar links to that week’s list, and you can tick items off, copy the list, or print it.
Calendar: the monthly calendar is a printable A4 landscape grid, with striped leftover days. On a phone it turns into a list of weeks.
Import and export: you can paste meals in bulk, in your own “Category: / Leftovers: / Ingredients:” format or a compact Name | Category | yes format. This makes entering 200 meals practical, and export gives the same format back.

Deploying

The app now uses PostgreSQL on the same host. Configure secrets and services using [the deployment guide](./family-meal-planner/README.md). PostgreSQL is not exposed through Cloudflare Tunnel; protect `/admin` and `/api/admin/*` with Cloudflare Access MFA.

Docker: copy `family-meal-planner/.env.example` to `family-meal-planner/.env`, configure it, then run `docker compose up -d --build` from `family-meal-planner`.
Proxmox: Open Shell run:
export COMMUNITY_SCRIPTS_URL=https://raw.githubusercontent.com/Jacob4Redstone/Family-Meal-Planner/main/family-meal-planner
bash -c "$(curl -fsSL $COMMUNITY_SCRIPTS_URL/ct/mealplanner.sh)"

Create the initial application administrator from the CLI before enabling public signup. Existing SQLite data can be imported into that administrator's private planner. Public signup requires verified email, SMTP, and Cloudflare Turnstile.
