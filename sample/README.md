# Demo sample: a deliberately buggy PR

`payment_service.py` is a fixture that simulates a realistic pull request adding
a payment/refund service. It has issues planted across every severity the
reviewer grades, so a live demo reliably produces a rich, credible review.

Use it to build a local "PR" you can run the whole pipeline against:

```bash
./scripts/create-sample-pr.sh
```

That prints a `REPO_URL` (a local `file://` repo) plus `BASE_SHA` / `HEAD_SHA`.

## Planted issues (the cheat sheet for presenters)

The reviewer should surface most or all of these. Use this list to narrate the
demo with confidence.

| Severity | Issue | Location |
|----------|-------|----------|
| BLOCKER | Hardcoded API key committed to source | `PAYMENT_API_KEY` |
| BLOCKER | SQL injection via string formatting | `get_user()` |
| BLOCKER | SQL injection via string formatting | `process_refund()` |
| BLOCKER | `eval()` on user-controlled input (RCE) | `run_promo_code()` |
| MAJOR | Logs full card number + API key (PCI violation) | `charge_card()` |
| MAJOR | No timeout / status check / error handling on HTTP call | `charge_card()` |
| MAJOR | No input validation on `amount` (negative/zero/non-numeric) | `charge_card()` |
| MAJOR | Bare `except:` silently swallows all errors | `process_refund()` |
| MAJOR | Missing-user case falls through to a crash | `process_refund()` |
| MINOR | Mutable default argument `metadata={}` | `charge_card()` |
| MINOR | Integer division truncates discount | `apply_discount()` |
| MINOR | Comparison to `None` with `==` | `process_refund()` |
| NIT | `pass` branch does nothing useful | `process_refund()` |

## Why these were chosen

They map directly to what enterprises care about in regulated code: leaked
secrets, injection, PCI/PII handling, and silent failure paths — exactly the
classes of defect that are expensive to catch late and embarrassing to ship.
