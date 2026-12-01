#pragma once

#include <chrono>
#include <optional>

namespace multidetect::x1
{
// A sample is the pack-power observation for the step starting at simTime.
// Each observation can debit at most one completed step. No clock extrapolation.
class PackPowerStep
{
  public: using Clock = std::chrono::nanoseconds;

  public: struct Sample
  {
    Clock simTime;
    double watts;
  };

  public: void Offer(Clock simTime, double watts)
  {
    if (simTime.count() >= 0 && (!latest || simTime > latest->simTime))
      latest = Sample{simTime, watts};
  }

  public: std::optional<Sample> Take(Clock now, Clock step)
  {
    if (!latest || step.count() <= 0 || latest->simTime != now - step ||
        (lastUsed && latest->simTime <= *lastUsed))
      return std::nullopt;
    lastUsed = latest->simTime;
    return latest;
  }

  private: std::optional<Sample> latest;
  private: std::optional<Clock> lastUsed;
};
}
