#include "CutoffBudget.hh"
#include "PackPowerStep.hh"

#include <array>
#include <chrono>
#include <iomanip>
#include <mutex>
#include <optional>
#include <sstream>
#include <stdexcept>
#include <string>

#include <gz/msgs/actuators.pb.h>
#include <gz/msgs/double.pb.h>
#include <gz/msgs/stringmsg.pb.h>
#include <gz/plugin/Register.hh>
#include <gz/sim/Joint.hh>
#include <gz/sim/Link.hh>
#include <gz/sim/Model.hh>
#include <gz/sim/System.hh>
#include <gz/sim/components/Actuators.hh>
#include <gz/transport/Node.hh>
#include <sdf/Element.hh>

namespace multidetect::x1
{
namespace sim = gz::sim;
namespace msgs = gz::msgs;

class PropulsionCutoff final : public sim::System,
    public sim::ISystemConfigure, public sim::ISystemConfigurePriority,
    public sim::ISystemPreUpdate, public sim::ISystemPostUpdate
{
  public: sim::System::PriorityType ConfigurePriority() override { return -1; }

  public: void Configure(const sim::Entity &entity, const std::shared_ptr<const sdf::Element> &sdf,
                         sim::EntityComponentManager &ecm, sim::EventManager &) override
  {
    model = sim::Model(entity);
    if (!model.Valid(ecm))
      throw std::runtime_error("propulsion cutoff must be mounted on the scoped model");
    for (size_t index = 0; index < kRotors; ++index)
    {
      rotors[index] = sim::Joint(model.JointByName(ecm, "rotor_" + std::to_string(index) + "_joint"));
      if (!rotors[index].Valid(ecm))
        throw std::runtime_error("missing scoped propulsion rotor");
      rotors[index].EnableVelocityCheck(ecm);
    }
    base = sim::Link(model.LinkByName(ecm, "base_link"));
    if (!base.Valid(ecm))
      throw std::runtime_error("missing scoped propulsion base link");
    base.EnableVelocityChecks(ecm);
    const auto inputTopic = sdf->Get<std::string>("motorInput");
    const auto prefix = sdf->Get<std::string>("scopeTopic");
    if (inputTopic.empty() || prefix.empty() ||
        !node.Subscribe(inputTopic, &PropulsionCutoff::OnCommand, this) ||
        !node.Subscribe(prefix + "/arm_wh", &PropulsionCutoff::OnArm, this) ||
        !node.Subscribe(prefix + "/pack_power_w", &PropulsionCutoff::OnPower, this))
      throw std::runtime_error("propulsion cutoff topics unavailable");
    output = node.Advertise<msgs::StringMsg>(prefix + "/readback");
    if (!output)
      throw std::runtime_error("propulsion cutoff readback topic unavailable");
  }

  public: void PreUpdate(const sim::UpdateInfo &info, sim::EntityComponentManager &ecm) override
  {
    if (info.paused)
      return;
    const auto now = std::chrono::duration_cast<std::chrono::nanoseconds>(info.simTime);
    const auto dt = std::chrono::duration_cast<std::chrono::nanoseconds>(info.dt);
    std::lock_guard<std::mutex> lock(mutex);
    usedPower = power.Take(now, dt);
    if (usedPower)
    {
      if (pendingArm && command)
      {
        if (usedPower->watts >= 900 && usedPower->watts <= 1300 && budget.Arm(*pendingArm))
          armedAt = now;
        pendingArm.reset();
      }
      // The power observation used to qualify the edge precedes the fault.
      if (armedAt != now)
        budget.Step(std::chrono::duration<double>(dt).count(), usedPower->watts);
    }
    else
    {
      // An armed budget loses its validity if a physics step has no power observation.
      budget.Step(0, 0);
    }
    if (!command && !budget.BlocksMotors())
      return;
    msgs::Actuators effective;
    if (command)
      effective = *command;
    if (budget.BlocksMotors())
    {
      effective.clear_velocity();
      for (size_t rotor = 0; rotor < kRotors; ++rotor)
        effective.add_velocity(0);
    }
    auto *component = ecm.Component<sim::components::Actuators>(model.Entity());
    if (component)
      *component = sim::components::Actuators(effective);
    else
      ecm.CreateComponent(model.Entity(), sim::components::Actuators(effective));
  }

  public: void PostUpdate(const sim::UpdateInfo &info, const sim::EntityComponentManager &ecm) override
  {
    if (info.paused || budget.Status() == CutoffBudget::State::Ready)
      return;
    std::ostringstream row;
    const auto simNs = std::chrono::duration_cast<std::chrono::nanoseconds>(info.simTime).count();
    std::lock_guard<std::mutex> lock(mutex);
    row << std::setprecision(17) << "{\"sim_ns\":" << simNs
        << ",\"state\":" << static_cast<int>(budget.Status())
        << ",\"armed_sim_ns\":" << armedAt->count()
        << ",\"energy_wh\":" << budget.RemainingWh()
        << ",\"all_commands_cut\":" << (budget.BlocksMotors() ? "true" : "false")
        << ",\"pack_sample\":";
    if (usedPower && std::isfinite(usedPower->watts))
      row << '[' << usedPower->simTime.count() << ',' << usedPower->watts << ']';
    else
      row << "null";
    row << ",\"joint_rad_s\":[";
    for (size_t index = 0; index < kRotors; ++index)
    {
      if (index)
        row << ',';
      const auto speed = rotors[index].Velocity(ecm);
      if (speed && speed->size() == 1 && std::isfinite((*speed)[0]))
        row << (*speed)[0];
      else
        row << "null";
    }
    row << "],\"base_pose_enu\":";
    const auto pose = base.WorldPose(ecm);
    if (pose && pose->IsFinite())
      row << '[' << pose->X() << ',' << pose->Y() << ',' << pose->Z() << ','
          << pose->Rot().W() << ',' << pose->Rot().X() << ',' << pose->Rot().Y() << ','
          << pose->Rot().Z() << ']';
    else
      row << "null";
    row << ",\"base_velocity_enu\":";
    const auto velocity = base.WorldLinearVelocity(ecm);
    if (velocity && velocity->IsFinite())
      row << '[' << velocity->X() << ',' << velocity->Y() << ',' << velocity->Z() << ']';
    else
      row << "null";
    row << '}';
    msgs::StringMsg message;
    message.set_data(row.str());
    output.Publish(message);
  }

  private: void OnCommand(const msgs::Actuators &msg)
  {
    if (msg.velocity_size() != kRotors || std::any_of(msg.velocity().begin(), msg.velocity().end(),
        [](double speed) { return !std::isfinite(speed) || speed < 0; }))
      return;
    std::lock_guard<std::mutex> lock(mutex);
    command = msg;
  }

  private: void OnArm(const msgs::Double &msg)
  {
    if (!std::isfinite(msg.data()) || msg.data() < 3.9 || msg.data() > 4.0)
      return;
    std::lock_guard<std::mutex> lock(mutex);
    pendingArm = msg.data();
  }

  private: void OnPower(const msgs::Double &msg)
  {
    if (!msg.has_header() || !msg.header().has_stamp())
      return;
    const auto &stamp = msg.header().stamp();
    if (stamp.sec() < 0 || stamp.sec() > 86400 || stamp.nsec() < 0 || stamp.nsec() >= 1000000000)
      return;
    const auto time = std::chrono::seconds(stamp.sec()) + std::chrono::nanoseconds(stamp.nsec());
    std::lock_guard<std::mutex> lock(mutex);
    power.Offer(time, msg.data());
  }

  private: static constexpr int kRotors = 4;
  private: sim::Model model{sim::kNullEntity};
  private: std::array<sim::Joint, kRotors> rotors;
  private: sim::Link base{sim::kNullEntity};
  private: CutoffBudget budget;
  private: std::optional<PackPowerStep::Clock> armedAt;
  private: std::mutex mutex;
  private: std::optional<msgs::Actuators> command;
  private: std::optional<double> pendingArm;
  private: PackPowerStep power;
  private: std::optional<PackPowerStep::Sample> usedPower;
  // Destroy the transport callbacks before any referenced state.
  private: gz::transport::Node node;
  private: gz::transport::Node::Publisher output;
};
}

GZ_ADD_PLUGIN(multidetect::x1::PropulsionCutoff, gz::sim::System,
              gz::sim::ISystemConfigure, gz::sim::ISystemConfigurePriority,
              gz::sim::ISystemPreUpdate, gz::sim::ISystemPostUpdate)
