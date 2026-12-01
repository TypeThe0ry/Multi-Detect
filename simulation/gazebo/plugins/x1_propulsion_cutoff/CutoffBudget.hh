#pragma once

#include <algorithm>
#include <cmath>

namespace multidetect::x1
{
// Only the isolated simulator's measured pack power may debit this reservoir.
class CutoffBudget
{
  public: enum class State { Ready, Armed, Depleted, Invalid };

  public: bool Arm(double energyWh)
  {
    if (state != State::Ready || !std::isfinite(energyWh) || energyWh < 3.9 || energyWh > 4.0)
      return false;
    remainingWh = energyWh;
    state = State::Armed;
    return true;
  }

  public: void Step(double seconds, double packWatts)
  {
    if (state != State::Armed)
      return;
    if (!std::isfinite(seconds) || seconds <= 0 ||
        !std::isfinite(packWatts) || packWatts < 900 || packWatts > 1300)
    {
      state = State::Invalid;
      return;
    }
    remainingWh = std::max(0.0, remainingWh - seconds * packWatts / 3600.0);
    if (remainingWh == 0)
      state = State::Depleted;
  }

  public: bool BlocksMotors() const { return state == State::Depleted || state == State::Invalid; }
  public: State Status() const { return state; }
  public: double RemainingWh() const { return remainingWh; }

  private: State state{State::Ready};
  private: double remainingWh{0.0};
};
}
