#include "CutoffBudget.hh"
#include "PackPowerStep.hh"

#include <limits>

using multidetect::x1::CutoffBudget;
using multidetect::x1::PackPowerStep;
using namespace std::chrono_literals;

int main()
{
  CutoffBudget budget;
  budget.Step(0.004, 1000);
  if (budget.BlocksMotors() || budget.Arm(5) || !budget.Arm(3.9))
    return 1;
  for (int i = 0; i < 2690; ++i)
    budget.Step(0.004, 1300);
  if (budget.BlocksMotors() || budget.RemainingWh() <= 0 || budget.Arm(4))
    return 2;
  for (int i = 0; i < 20; ++i)
    budget.Step(0.004, 1300);
  if (budget.Status() != CutoffBudget::State::Depleted || budget.RemainingWh() != 0 || budget.Arm(4))
    return 3;
  CutoffBudget lostReadback;
  if (!lostReadback.Arm(4))
    return 4;
  lostReadback.Step(0.004, std::numeric_limits<double>::quiet_NaN());
  lostReadback.Step(0.004, 900);
  if (!lostReadback.BlocksMotors() || lostReadback.Status() != CutoffBudget::State::Invalid || lostReadback.Arm(4))
    return 5;

  PackPowerStep source;
  source.Offer(4ms, 1000);
  if (source.Take(4ms, 4ms) || source.Take(8ms, 0ms))
    return 6;  // Future/current observations and paused steps do not debit.
  auto accepted = source.Take(8ms, 4ms);
  if (!accepted || accepted->watts != 1000 || accepted->simTime != 4ms)
    return 7;
  source.Offer(4ms, 1200);
  source.Offer(0ms, 1200);
  if (source.Take(8ms, 4ms) || source.Take(12ms, 4ms))
    return 8;  // Duplicate, reordered and stale observations cannot be reused.
  source.Offer(8ms, 900);
  if (!source.Take(12ms, 4ms))
    return 9;

}
