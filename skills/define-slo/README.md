# define-slo

`define-slo` is an agent skill for teams deciding what people should be able to count on when they use a service. It helps you turn an expectation like “the morning report should be ready when finance starts work” into a service-level objective (SLO), a measurable target for how often the service delivers what people need. If you already have a target, the skill helps you check whether your dashboard can tell when you miss it.

## A report that never ran

Suppose finance expects a report by 9 a.m. every day. Over 30 days, the scheduler started 29 jobs. Every one finished on time, so the dashboard shows 100% success. On the morning the scheduler skipped, there was no failed job to count. There was also no report.

You could give your agent the dashboard query and ask:

> Use define-slo to review our morning report. Finance says they missed a delivery last month. Would that show up in this query?

The agent starts with a short plan. In this case, it would compare the delivery schedule with the jobs the query counts, then look for evidence of when each report became available to finance. If 29 reports were readable by the deadline, the service met the expectation on 29 of 30 mornings. If the only evidence is a job’s completion time, delivery is still an open question.

That distinction shapes the proposal you get back. The agent describes what counts as a scheduled delivery, what makes it successful, where to measure it, and over what period. It also explains what the target allows in practice. For a daily report measured over 30 days, even one missed delivery takes the result below 99%. Whether finance can tolerate that miss is a decision for the team.

## Using it with your agent

Copy the complete `define-slo` folder into the skills directory your agent uses. Keep the references beside [SKILL.md](SKILL.md). To draft a new objective, tell the agent who depends on the service and what they expect from it. To review an existing one, share its wording and, if available, the query behind it or an incident you think it should have caught.

The review is read-only, and the findings come back in the conversation. If the agent proposes changing code, instrumentation, or a dashboard, it explains the specific edit and how it would verify the result. It waits for your approval before making the change.

## Update: Checking what the dashboard counts

The agent now traces individual events through both the dashboard query and the proposed objective. In the checkout example, one submission never reaches the server and another reaches it twice after a retry. The dashboard counts four responses from four submissions. Those totals agree by coincidence. Following each submission through checkout shows that three responses carried a successful status, yet only two shoppers saw the right result on time.

The review also gives the team a clearer decision when some outcomes are missing. Suppose 10,000 people submitted an order and the target allows 10 misses. Once 15 misses are confirmed, the team knows it missed the target, even if it is still waiting for some of the other results. The agent explains what the evidence supports, whether the objective is ready to adopt, and what a pilot would need to establish. The [measurement checks](references/measurement-checks.md) also cover targets for infrequent events and outages that affect one group of users.

## References

The same reasoning applies to a checkout request that never reaches the server or a pipeline that finishes with stale data. The skill includes a [worked checkout review](references/checkout.md) and a [guide to choosing what to measure](references/indicator-choices.md). For the reasoning behind the method, the [source notes](references/source-notes.md) point to the relevant sections of Google’s SRE books, its *Art of SLOs* workshop, and the AWS reliability guidance.
